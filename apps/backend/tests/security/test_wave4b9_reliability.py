"""Isolated regression tests for Wave 4B-9:
1. Recovery lock ordering (User -> PasswordResetToken) across issuance, password reset,
   and Google recovery, plus PostgreSQL FOR UPDATE compilation check.
   NOTE: Live PostgreSQL concurrency execution requires a real PostgreSQL server and is
   reported UNVERIFIED when PostgreSQL is unavailable.
2. Upload streaming cleanup on asyncio.CancelledError (with propagation & isolation).
3. SQLite interrupted PasswordResetToken index creation recovery for ALL declared indexes.
4. ChromaDB partial-delete recovery after post-catalog delete_log/delete_topic failure,
   plus a native-Windows-only handle lifecycle test (skipped/UNVERIFIED on non-Windows).
"""

import asyncio
import os
import sqlite3
import sys
import tempfile
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.dialects import postgresql

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.api.v1.endpoints import documents as documents_endpoint
from app.core.config import PROJECT_ROOT, settings
from app.core.security import get_password_hash
from app.db.models import Document, PasswordResetToken, User
from app.db.session import SessionLocal, ensure_password_reset_tokens_table, init_db
from app.rag.vectorstore.chroma import ChromaVectorStore
from app.services import recovery_service as recovery_mod
from app.services.recovery_service import hash_recovery_token, recovery_service

init_db()


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _create_user_with_token(
    db,
    *,
    password_reset_required: bool = False,
    google_sub: str | None = None,
    is_active: bool = True,
    token_expired: bool = False,
):
    tag = uuid.uuid4().hex[:8]
    email = f"w4b9.{tag}@example.com"
    user = User(
        full_name="Wave 4B9 User",
        email=email,
        hashed_password=get_password_hash("OldStrongPass!2026"),
        is_active=is_active,
        password_reset_required=password_reset_required,
        google_sub=google_sub,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    raw_token = f"tok_{uuid.uuid4().hex}"
    now = _utc_now_naive()
    expires_at = now - timedelta(minutes=5) if token_expired else now + timedelta(minutes=30)
    tok = PasswordResetToken(
        user_id=user.id,
        email=email.lower(),
        token_hash=hash_recovery_token(raw_token),
        expires_at=expires_at,
        created_at=now - timedelta(minutes=10),
    )
    db.add(tok)
    db.commit()
    db.refresh(tok)
    return user, raw_token, tok


def test_wave4b9_uses_isolated_database():
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    prod_db = (PROJECT_ROOT / "data" / "docmind.db").resolve()
    configured_db = Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve()
    assert configured_db == isolated_db.resolve()
    assert configured_db != prod_db


def test_recovery_lock_ordering_and_pg_for_update():
    """Verify User is locked BEFORE PasswordResetToken update across all recovery paths."""
    db = SessionLocal()
    try:
        # 1. Verify PostgreSQL FOR UPDATE compilation of _lock_user_for_token's user query
        pg_dialect = postgresql.dialect()
        pg_sql = str(
            db.query(User)
            .filter(User.id == 1)
            .with_for_update()
            .statement.compile(dialect=pg_dialect)
        )
        assert "FOR UPDATE" in pg_sql.upper(), f"Expected FOR UPDATE in PG query, got: {pg_sql}"

        # 2. Verify SQL execution order in reset_password_with_token (User SELECT before token UPDATE)
        user, raw_token, _ = _create_user_with_token(db)
        user_email = user.email
        db.commit()

        events_log: list[str] = []

        def _capture_sql(conn, cursor, statement, parameters, context, executemany):
            stmt_u = " ".join(statement.upper().split())
            if stmt_u.startswith("SELECT ") and "FROM USERS" in stmt_u:
                events_log.append("SELECT_USER")
            elif stmt_u.startswith("UPDATE PASSWORD_RESET_TOKENS"):
                events_log.append("UPDATE_TOKEN")
            elif stmt_u.startswith("UPDATE USERS"):
                events_log.append("UPDATE_USER")

        bind = db.get_bind()
        event.listen(bind, "before_cursor_execute", _capture_sql)
        try:
            # Verify the ACTUAL locking User query (compiled with FOR UPDATE for PostgreSQL)
            # executes BEFORE any UPDATE PASSWORD_RESET_TOKENS statement — ordinary SELECTs
            # from users do not satisfy this assertion.
            orig_with_for_update = type(db.query(User)).with_for_update
            locked_sqls: list[str] = []

            def _track_for_update(self, *args, **kwargs):
                locked_q = orig_with_for_update(self, *args, **kwargs)
                compiled_pg_sql = " ".join(
                    str(locked_q.statement.compile(dialect=pg_dialect)).upper().split()
                )
                assert "FROM USERS" in compiled_pg_sql and "FOR UPDATE" in compiled_pg_sql, (
                    f"Expected locking SELECT ... FROM users ... FOR UPDATE, got: {compiled_pg_sql}"
                )
                locked_sqls.append(compiled_pg_sql)
                orig_first = locked_q.first

                def _recording_first():
                    events_log.append("LOCK_USER_FOR_UPDATE")
                    return orig_first()

                locked_q.first = _recording_first
                return locked_q

            with patch.object(
                recovery_mod,
                "_acquire_sqlite_immediate_tx",
                return_value="postgresql",
            ), patch.object(type(db.query(User)), "with_for_update", _track_for_update):
                ok, err = recovery_service.reset_password_with_token(
                    db, raw_token, "NewStrongPass!2026"
                )
            assert ok is True and err is None
            assert len(locked_sqls) == 1, "reset_password_with_token must lock User with FOR UPDATE on PG"
            assert events_log.index("LOCK_USER_FOR_UPDATE") < events_log.index("UPDATE_TOKEN")

            # 3. Verify same strict locking order in recover_google_with_token
            user2, raw_token2, _ = _create_user_with_token(db, password_reset_required=True)
            events_log.clear()
            locked_sqls.clear()
            with patch.object(
                recovery_mod,
                "_acquire_sqlite_immediate_tx",
                return_value="postgresql",
            ), patch.object(type(db.query(User)), "with_for_update", _track_for_update):
                ok2, code2, _ = recovery_service.recover_google_with_token(
                    db,
                    raw_token2,
                    {"sub": f"gsub_{uuid.uuid4().hex[:8]}", "email": user2.email},
                )
            assert ok2 is True and code2 is None
            assert len(locked_sqls) == 1, "recover_google_with_token must lock User with FOR UPDATE on PG"
            assert events_log.index("LOCK_USER_FOR_UPDATE") < events_log.index("UPDATE_TOKEN")

            # 4. Verify request_password_reset locks User with FOR UPDATE before invalidating tokens
            events_log.clear()
            locked_sqls.clear()
            with (
                patch.object(
                    recovery_mod,
                    "_acquire_sqlite_immediate_tx",
                    return_value="postgresql",
                ),
                patch.object(type(db.query(User)), "with_for_update", _track_for_update),
                patch.object(
                    recovery_mod.email_service, "send_recovery_email", return_value=None
                ),
            ):
                recovery_service.request_password_reset(db, user_email)
            assert len(locked_sqls) == 1, "request_password_reset must lock User with FOR UPDATE on PG"
            assert "LOCK_USER_FOR_UPDATE" in events_log
            if "UPDATE_TOKEN" in events_log:
                assert events_log.index("LOCK_USER_FOR_UPDATE") < events_log.index("UPDATE_TOKEN")
        finally:
            event.remove(bind, "before_cursor_execute", _capture_sql)
    finally:
        db.close()


def test_recovery_security_checks_and_error_precedence():
    """Inactive, Google-only, and invalid/expired token checks stay intact without leaks."""
    db = SessionLocal()
    try:
        # Inactive user rejected without consuming token
        _, tok_inactive, tok_row = _create_user_with_token(db, is_active=False)
        ok, msg = recovery_service.reset_password_with_token(db, tok_inactive, "NewPass!2026")
        assert not ok and msg == recovery_mod.INVALID_TOKEN_MESSAGE
        db.refresh(tok_row)
        assert tok_row.used_at is None

        # Google-only user (google_sub set, password_reset_required=False) rejected
        _, tok_gonly, _ = _create_user_with_token(
            db, google_sub=f"gsub_{uuid.uuid4().hex[:8]}", password_reset_required=False
        )
        ok, msg = recovery_service.reset_password_with_token(db, tok_gonly, "NewPass!2026")
        assert not ok and msg == recovery_mod.INVALID_TOKEN_MESSAGE

        # Expired token for already-linked account returns invalid_token (never leaks already_linked)
        user_linked, tok_exp, _ = _create_user_with_token(
            db,
            google_sub=f"gsub_{uuid.uuid4().hex[:8]}",
            password_reset_required=True,
            token_expired=True,
        )
        ok, code, _ = recovery_service.recover_google_with_token(
            db, tok_exp, {"sub": f"other_{uuid.uuid4().hex[:8]}", "email": user_linked.email}
        )
        assert not ok and code == "invalid_token"
    finally:
        db.close()


def test_concurrent_issuance_reset_and_google_recovery_sqlite():
    """Verify no unhandled errors and single-use guarantees under concurrent SQLite access."""
    setup_db = SessionLocal()
    try:
        user, raw_token, _ = _create_user_with_token(setup_db, password_reset_required=True)
        email = user.email
        user_id = user.id
    finally:
        setup_db.close()

    barrier = threading.Barrier(3)
    results: dict[str, object] = {}
    errors: list[BaseException] = []

    def _run_issue():
        s = SessionLocal()
        try:
            barrier.wait(timeout=5.0)
            with patch.object(recovery_mod.email_service, "send_recovery_email", return_value=None):
                recovery_service.request_password_reset(s, email)
            results["issue"] = "done"
        except BaseException as exc:
            errors.append(exc)
        finally:
            s.close()

    def _run_reset():
        s = SessionLocal()
        try:
            barrier.wait(timeout=5.0)
            results["reset"] = recovery_service.reset_password_with_token(
                s, raw_token, "ConcurrentNewPass!2026"
            )
        except BaseException as exc:
            errors.append(exc)
        finally:
            s.close()

    def _run_google():
        s = SessionLocal()
        try:
            barrier.wait(timeout=5.0)
            results["google"] = recovery_service.recover_google_with_token(
                s, raw_token, {"sub": f"gsub_{uuid.uuid4().hex[:8]}", "email": email}
            )
        except BaseException as exc:
            errors.append(exc)
        finally:
            s.close()

    threads = [
        threading.Thread(target=_run_issue),
        threading.Thread(target=_run_reset),
        threading.Thread(target=_run_google),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert not errors, f"Unexpected concurrent recovery errors: {errors}"
    reset_ok = results["reset"][0]
    google_ok = results["google"][0]
    assert not (reset_ok and google_ok), "Single-use token must never succeed for both reset and Google recovery"

    # Second attempt with same token must always fail
    check_db = SessionLocal()
    try:
        if reset_ok or google_ok:
            ok_again, _ = recovery_service.reset_password_with_token(
                check_db, raw_token, "AnotherPass!2026"
            )
            assert ok_again is False
        # Verify user row exists cleanly
        assert check_db.query(User).filter(User.id == user_id).first() is not None
    finally:
        check_db.close()


class _FakeUploadFile:
    def __init__(self, filename: str, chunks: list[bytes], raise_after_first: BaseException | None = None):
        self.filename = filename
        self._chunks = list(chunks)
        self._idx = 0
        self._raise_after_first = raise_after_first

    async def read(self, size: int = -1) -> bytes:
        if self._idx == 1 and self._raise_after_first is not None:
            raise self._raise_after_first
        if self._idx >= len(self._chunks):
            return b""
        data = self._chunks[self._idx]
        self._idx += 1
        return data


def test_upload_cancellation_and_exception_cleanup_and_isolation():
    """CancelledError removes partial file and propagates without touching other uploads."""
    db = SessionLocal()
    try:
        tag = uuid.uuid4().hex[:8]
        user = User(
            full_name="Upload Cancel User",
            email=f"cancel.{tag}@example.com",
            hashed_password=get_password_hash("StrongPass!2026"),
            is_active=True,
            password_reset_required=False,
        )
        db.add(user)
        db.commit()
        db.refresh(user)

        with tempfile.TemporaryDirectory() as tmp_upload_dir:
            user_dir = Path(tmp_upload_dir) / f"user_{user.id}"
            user_dir.mkdir(parents=True, exist_ok=True)
            existing_file = user_dir / "existing_completed_doc.txt"
            existing_file.write_bytes(b"completed upload content")

            # Seed committed Document row for the existing file
            existing_doc = Document(
                user_id=user.id,
                filename="existing_completed_doc.txt",
                file_type=".txt",
                file_size=len(b"completed upload content"),
                file_path=str(existing_file),
                chunk_count=1,
                vector_collection_name=f"col_existing_{tag}",
                status="ready",
            )
            db.add(existing_doc)
            db.commit()

            with patch.object(documents_endpoint, "UPLOAD_DIR", tmp_upload_dir):
                # 1. asyncio.CancelledError cleans up partial file and propagates
                cancelled_file = _FakeUploadFile(
                    "report.txt",
                    [b"partial-chunk-1"],
                    raise_after_first=asyncio.CancelledError(),
                )
                raised_cancelled = False
                try:
                    asyncio.run(
                        documents_endpoint.upload_document(
                            background_tasks=BackgroundTasks(),
                            file=cancelled_file,
                            db=db,
                            current_user=user,
                        )
                    )
                except asyncio.CancelledError:
                    raised_cancelled = True

                assert raised_cancelled, "asyncio.CancelledError must propagate unchanged"
                remaining_after_cancel = sorted(p.name for p in user_dir.iterdir())
                assert remaining_after_cancel == ["existing_completed_doc.txt"], (
                    f"Partial file left behind after cancel: {remaining_after_cancel}"
                )
                assert existing_file.read_bytes() == b"completed upload content"

                # 2. Ordinary exception cleans up partial file and returns HTTP 500
                failing_file = _FakeUploadFile(
                    "broken.txt",
                    [b"partial-chunk-err"],
                    raise_after_first=RuntimeError("simulated stream failure"),
                )
                raised_500 = False
                try:
                    asyncio.run(
                        documents_endpoint.upload_document(
                            background_tasks=BackgroundTasks(),
                            file=failing_file,
                            db=db,
                            current_user=user,
                        )
                    )
                except HTTPException as exc:
                    raised_500 = exc.status_code == 500

                assert raised_500, "Ordinary read failure should return HTTP 500"
                assert sorted(p.name for p in user_dir.iterdir()) == ["existing_completed_doc.txt"]

                # 3. Normal upload succeeds and preserves existing upload
                good_file = _FakeUploadFile("good.txt", [b"hello ", b"world"])
                bt = BackgroundTasks()
                resp = asyncio.run(
                    documents_endpoint.upload_document(
                        background_tasks=bt,
                        file=good_file,
                        db=db,
                        current_user=user,
                    )
                )
                assert resp["document"]["file_size"] == 11
                assert len(bt.tasks) == 1
                files_now = sorted(p.name for p in user_dir.iterdir())
                assert len(files_now) == 2 and "existing_completed_doc.txt" in files_now
    finally:
        db.close()


def test_sqlite_reset_token_index_recovery_all_declared_indexes():
    """Interrupted SQLite index creation restores ALL PasswordResetToken.__table__.indexes."""
    expected_specs = {
        idx.name: ([col.name for col in idx.columns], bool(idx.unique))
        for idx in PasswordResetToken.__table__.indexes
    }
    assert "ix_password_reset_tokens_token_hash" in expected_specs
    assert expected_specs["ix_password_reset_tokens_token_hash"][1] is True
    assert "ix_password_reset_tokens_email_created_at" in expected_specs

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "reset_idx_test.db"
        eng = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        try:
            # 1. Normal creation creates all metadata-defined indexes
            ensure_password_reset_tokens_table(eng)
            with eng.connect() as conn:
                actual = {
                    idx["name"]: (list(idx["column_names"]), bool(idx["unique"]))
                    for idx in inspect(conn).get_indexes("password_reset_tokens")
                }
            for name, spec in expected_specs.items():
                assert name in actual, f"Missing index on initial create: {name}"
                assert actual[name] == spec, f"Index mismatch for {name}: {actual[name]} != {spec}"

            # Insert a record to verify preservation across recovery
            now_iso = _utc_now_naive().isoformat(sep=" ")
            token_hash = "a" * 64
            with eng.begin() as conn:
                conn.exec_driver_sql(
                    "INSERT INTO password_reset_tokens "
                    "(user_id, email, token_hash, expires_at, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (1, "keep@example.com", token_hash, now_iso, now_iso),
                )

            # 2. Simulate interruption leaving table intact with ALL declared indexes missing
            with eng.begin() as conn:
                for idx_name in expected_specs:
                    conn.exec_driver_sql(f"DROP INDEX IF EXISTS {idx_name}")
            with eng.connect() as conn:
                assert not {
                    idx["name"] for idx in inspect(conn).get_indexes("password_reset_tokens")
                }.intersection(expected_specs)

            # 3. Recovery restores ALL declared indexes with exact columns & uniqueness
            ensure_password_reset_tokens_table(eng)
            with eng.connect() as conn:
                restored = {
                    idx["name"]: (list(idx["column_names"]), bool(idx["unique"]))
                    for idx in inspect(conn).get_indexes("password_reset_tokens")
                }
                rows = conn.exec_driver_sql(
                    "SELECT user_id, email, token_hash FROM password_reset_tokens"
                ).fetchall()

            for name, spec in expected_specs.items():
                assert name in restored, f"Recovery failed to restore index: {name}"
                assert restored[name] == spec, f"Restored index mismatch for {name}: {restored[name]} != {spec}"
            assert rows == [(1, "keep@example.com", token_hash)], "Existing row must remain intact"

            # 4. Partial interruption (only unique token_hash index missing) is also restored
            with eng.begin() as conn:
                conn.exec_driver_sql("DROP INDEX IF EXISTS ix_password_reset_tokens_token_hash")
            ensure_password_reset_tokens_table(eng)
            with eng.connect() as conn:
                restored_partial = {
                    idx["name"]: (list(idx["column_names"]), bool(idx["unique"]))
                    for idx in inspect(conn).get_indexes("password_reset_tokens")
                }
            assert restored_partial["ix_password_reset_tokens_token_hash"] == expected_specs[
                "ix_password_reset_tokens_token_hash"
            ]

            # Verify uniqueness constraint is actually enforced
            dup_rejected = False
            try:
                with eng.begin() as conn:
                    conn.exec_driver_sql(
                        "INSERT INTO password_reset_tokens "
                        "(user_id, email, token_hash, expires_at, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (2, "dup@example.com", token_hash, now_iso, now_iso),
                    )
            except Exception:
                dup_rejected = True
            assert dup_rejected, "Unique token_hash index must reject duplicate hashes"

            # 5. Re-running recovery is safe & idempotent
            ensure_password_reset_tokens_table(eng)
            with eng.connect() as conn:
                rows_after = conn.exec_driver_sql(
                    "SELECT user_id, email, token_hash FROM password_reset_tokens"
                ).fetchall()
            assert rows_after == [(1, "keep@example.com", token_hash)]
        finally:
            eng.dispose()


def test_chroma_partial_delete_post_catalog_failure_and_retry():
    """Verify recovery when deletion fails after catalog removal with orphaned segment files.

    NOTE: On ChromaDB 1.5.9 (RustBindingsAPI), Python-level delete_topic/delete_log hooks do
    not exist, so this simulates a post-catalog failure leaving an orphaned segment directory
    and verifies retry cleanup without touching active collections.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        with patch.object(settings, "CHROMADB_DIR", tmpdir):
            store = ChromaVectorStore()
            try:
                assert store.client is not None

                target_name = f"w4b9_target_{uuid.uuid4().hex[:8]}"
                active_name = f"w4b9_active_{uuid.uuid4().hex[:8]}"
                target_col = store.get_or_create_collection(target_name)
                active_col = store.get_or_create_collection(active_name)
                target_col.add(ids=["t1"], embeddings=[[0.1, 0.2, 0.3]], documents=["secret target text"])
                active_col.add(ids=["a1"], embeddings=[[0.9, 0.8, 0.7]], documents=["active keep text"])

                seg_ids = store._read_all_collection_segment_ids(target_name)
                assert seg_ids, "Expected at least one segment UUID for target collection"
                orphan_dir = Path(tmpdir) / seg_ids[0]

                # If ChromaDB 0.4.x SegmentAPI is active, hook producer directly; otherwise wrap
                # client.delete_collection to leave an orphaned segment dir and raise after removal.
                producer = getattr(getattr(store.client, "_server", None), "_producer", None)
                hook_name = None
                if producer is not None:
                    if hasattr(producer, "delete_topic"):
                        hook_name = "delete_topic"
                    elif hasattr(producer, "delete_log"):
                        hook_name = "delete_log"

                if producer is not None and hook_name is not None:
                    real_hook = getattr(producer, hook_name)
                    calls = {"count": 0}

                    def _fail_once(*args, **kwargs):
                        calls["count"] += 1
                        if calls["count"] == 1:
                            raise RuntimeError(f"Simulated {hook_name} failure after catalog removal")
                        return real_hook(*args, **kwargs)

                    with patch.object(producer, hook_name, side_effect=_fail_once):
                        assert store.delete_collection(target_name) is False
                        assert target_name in store.list_pending_deletes()
                else:
                    real_delete = store.client.delete_collection

                    def _partial_delete(name: str):
                        real_delete(name=name)
                        orphan_dir.mkdir(parents=True, exist_ok=True)
                        (orphan_dir / "header.bin").write_bytes(b"simulated-hnsw-artifact")
                        raise RuntimeError("Simulated post-catalog delete_topic/delete_log failure")

                    with patch.object(store.client, "delete_collection", side_effect=_partial_delete):
                        assert store.delete_collection(target_name) is False
                        assert target_name in store.list_pending_deletes()
                        assert orphan_dir.exists()

                # Subsequent retry succeeds, removes orphaned dir, and clears pending registry
                assert store.delete_collection(target_name) is True
                assert target_name not in store.list_pending_deletes()
                assert not orphan_dir.exists()

                # Active control collection remains intact
                kept = store.get_collection(active_name)
                assert kept is not None
                assert kept.count() == 1
                assert kept.get(ids=["a1"])["documents"] == ["active keep text"]
            finally:
                close_fn = getattr(store.client, "close", None)
                if callable(close_fn):
                    close_fn()


def _skip_test(reason: str):
    try:
        import pytest
    except ImportError:
        return f"SKIPPED ({reason})"
    pytest.skip(reason)


def test_windows_partial_delete_hnsw_handles_native():
    """Native Windows regression test for HNSW open-handle behavior after partial delete.

    Must run on a native Windows host (os.name == 'nt'); skipped elsewhere so simulated
    runs are never misrepresented as native Windows verification.
    """
    if os.name != "nt":
        return _skip_test("UNVERIFIED: requires native Windows host")

    with tempfile.TemporaryDirectory() as tmpdir:
        with patch.object(settings, "CHROMADB_DIR", tmpdir):
            store = ChromaVectorStore()
            try:
                assert store.client is not None
                target_name = f"w4b9_win_target_{uuid.uuid4().hex[:8]}"
                active_name = f"w4b9_win_active_{uuid.uuid4().hex[:8]}"
                t_col = store.get_or_create_collection(target_name)
                a_col = store.get_or_create_collection(active_name)
                t_col.add(ids=["wt1"], embeddings=[[0.1, 0.2, 0.3]], documents=["win target"])
                a_col.add(ids=["wa1"], embeddings=[[0.9, 0.8, 0.7]], documents=["win active"])

                producer = getattr(getattr(store.client, "_server", None), "_producer", None)
                hook_name = None
                if producer is not None:
                    if hasattr(producer, "delete_topic"):
                        hook_name = "delete_topic"
                    elif hasattr(producer, "delete_log"):
                        hook_name = "delete_log"

                if producer is None or hook_name is None:
                    return _skip_test(
                        "UNVERIFIED: installed ChromaDB does not expose SegmentAPI producer hook"
                    )

                with patch.object(
                    producer,
                    hook_name,
                    side_effect=RuntimeError(f"Simulated Windows {hook_name} failure"),
                ):
                    assert store.delete_collection(target_name) is False

                # Retry with the same live client: fails if HNSW handles remain open on Windows
                assert store.delete_collection(target_name) is True
                assert target_name not in store.list_pending_deletes()
                assert store.get_collection(active_name).count() == 1
            finally:
                close_fn = getattr(store.client, "close", None)
                if callable(close_fn):
                    close_fn()


if __name__ == "__main__":
    tests = [
        test_wave4b9_uses_isolated_database,
        test_recovery_lock_ordering_and_pg_for_update,
        test_recovery_security_checks_and_error_precedence,
        test_concurrent_issuance_reset_and_google_recovery_sqlite,
        test_upload_cancellation_and_exception_cleanup_and_isolation,
        test_sqlite_reset_token_index_recovery_all_declared_indexes,
        test_chroma_partial_delete_post_catalog_failure_and_retry,
        test_windows_partial_delete_hnsw_handles_native,
    ]
    skip_exc_types: tuple[type[BaseException], ...] = ()
    try:
        import pytest as _pytest

        skip_exc_types = (_pytest.skip.Exception,)
    except ImportError:
        pass

    passed = 0
    skipped = 0
    for fn in tests:
        try:
            outcome = fn()
        except skip_exc_types as exc:
            skipped += 1
            print(f"⊘ {fn.__name__} SKIPPED ({exc})")
            continue
        if isinstance(outcome, str) and outcome.startswith("SKIPPED"):
            skipped += 1
            print(f"⊘ {fn.__name__} {outcome}")
        else:
            passed += 1
            print(f"✓ {fn.__name__} PASSED")
    print(f"WAVE 4B-9 SUMMARY: {passed} PASSED, {skipped} SKIPPED!")
