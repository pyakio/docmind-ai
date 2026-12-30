"""Regression tests for Infrastructure & Security Closure findings.

Covers:
1. ChromaDB deletion correctness (catalog + segment cleanup, exact not-found matching,
   partial failure retryability, durable pending registry, active-segment protection).
2. Docker Compose SECRET_KEY runtime forwarding and production validation without secret leakage.
3. Google Sign-In referrer policy, URL fragment recovery token handling, and GIS callback guards.
4. Related reliability fixes:
   - Concurrent schema migrations (google_sub, lease columns, token_version).
   - Worker rollback between tombstones during reconcile_stale_processing_documents.
   - Cleanup of partially indexed vectors belonging to a failed active attempt.
   - External embedding API blocking in isolated test runs.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path
from unittest.mock import patch

from chromadb import errors as chromadb_errors
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import OperationalError

_ChromaNotFoundError = getattr(chromadb_errors, "NotFoundError", None)
_ChromaInvalidCollectionError = getattr(chromadb_errors, "InvalidCollectionException", None)

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.core.config import PROJECT_ROOT, Settings, settings, validate_secret_key_configuration
from app.core.constants import (
    DOCUMENT_STATUS_DELETING,
    DOCUMENT_STATUS_FAILED,
    DOCUMENT_STATUS_PROCESSING,
)
from app.core.security import get_password_hash
from app.db.models import Document, User
from app.db.session import (
    SessionLocal,
    ensure_documents_lease_columns,
    ensure_users_google_sub_column,
    ensure_users_token_version_column,
    init_db,
)
from app.rag.embeddings.service import embedding_service
from app.rag.vectorstore.chroma import PENDING_DELETES_FILENAME, vector_store_service
from app.services.document_service import document_service
from app.services.recovery_service import build_recovery_url
from app.workers.ingestion_worker import ingest_document_task, reconcile_stale_processing_documents

init_db()


def _create_user(db, prefix: str) -> User:
    user = User(
        full_name=f"Infra {prefix}",
        email=f"{prefix}_{uuid.uuid4().hex[:8]}@example.com",
        hashed_password=get_password_hash("StrongPassword123!"),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _create_doc(db, user_id: int, file_path: str, status: str, col_name: str) -> Document:
    doc = Document(
        user_id=user_id,
        filename=f"{uuid.uuid4().hex[:6]}.txt",
        file_type=".txt",
        file_size=64,
        file_path=file_path,
        chunk_count=0,
        vector_collection_name=col_name,
        status=status,
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)
    return doc


def test_infra_closure_uses_isolated_db_and_blocks_external_embeddings():
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    prod_db = (PROJECT_ROOT / "data" / "docmind.db").resolve()
    configured_db = Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve()
    assert configured_db == isolated_db.resolve()
    assert configured_db != prod_db

    assert embedding_service.openai_client is None
    assert embedding_service.gemini_configured is False
    assert embedding_service._active_backend == "local_onnx"

    # Fresh subprocess with real-looking API keys must still block external embeddings
    env = os.environ.copy()
    env["OPENAI_API_KEY"] = "sk-test-must-never-be-called"
    env["GEMINI_API_KEY"] = "gem-test-must-never-be-called"
    code = (
        f"import sys; sys.path.insert(0, {str(BACKEND_DIR)!r}); "
        "from tests.isolated_env import setup_isolated_test_env, cleanup_isolated_test_env; "
        "setup_isolated_test_env(); "
        "from app.rag.embeddings.service import embedding_service; "
        "assert embedding_service.openai_client is None; "
        "assert embedding_service.gemini_configured is False; "
        "assert embedding_service._active_backend == 'local_onnx'; "
        "cleanup_isolated_test_env()"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"Subprocess failed: {result.stderr}"


def test_chroma_delete_removes_catalog_and_segment_dir():
    col_name = f"infra_del_{uuid.uuid4().hex[:8]}"
    col = vector_store_service.get_or_create_collection(col_name)
    col.add(
        ids=["c1", "c2"],
        embeddings=[[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]],
        documents=["alpha", "beta"],
    )
    exists_before, seg_ids, _ = vector_store_service._read_catalog_state(col_name)
    assert exists_before is True
    assert len(seg_ids) == 1
    seg_dir = Path(vector_store_service.persist_dir) / seg_ids[0]
    assert seg_dir.exists()

    assert vector_store_service.delete_collection(col_name) is True
    exists_after, _, _ = vector_store_service._read_catalog_state(col_name)
    assert exists_after is False
    assert not seg_dir.exists()
    pending = vector_store_service._load_pending_deletes()
    assert col_name not in pending


def test_chroma_delete_already_absent_confirmed_only_when_exact():
    absent_col = f"infra_absent_{uuid.uuid4().hex[:8]}"
    assert vector_store_service.delete_collection(absent_col) is True

    # Generic 'not found' errors must NEVER be misclassified as deleted
    bad_exceptions = [
        ValueError("segment directory not found"),
        RuntimeError("file not found during segment unlink"),
        ValueError("Collection some_other_col does not exist."),
    ]
    if _ChromaNotFoundError is not None:
        bad_exceptions.append(_ChromaNotFoundError("Segment not found"))
    for bad_exc in bad_exceptions:
        with patch.object(vector_store_service.client, "delete_collection", side_effect=bad_exc):
            assert vector_store_service.delete_collection(absent_col) is False

    # Version-compatible missing-collection errors must fail closed if get_collection still sees the collection
    missing_exc = (
        _ChromaNotFoundError(f"Collection [{absent_col}] does not exist")
        if _ChromaNotFoundError is not None
        else ValueError(f"Collection {absent_col} does not exist.")
    )
    with (
        patch.object(vector_store_service.client, "delete_collection", side_effect=missing_exc),
        patch.object(vector_store_service.client, "get_collection", return_value=object()),
    ):
        assert vector_store_service.delete_collection(absent_col) is False

    # ChromaDB 1.0.0 typo ("does not exists") and 0.5.x InvalidCollectionException must also be recognized
    with patch.object(
        vector_store_service.client,
        "delete_collection",
        side_effect=ValueError(f"Collection [{absent_col}] does not exists"),
    ):
        assert vector_store_service.delete_collection(absent_col) is True
    if _ChromaInvalidCollectionError is not None:
        with patch.object(
            vector_store_service.client,
            "delete_collection",
            side_effect=_ChromaInvalidCollectionError(f"Collection {absent_col} does not exist."),
        ):
            assert vector_store_service.delete_collection(absent_col) is True

    # Corrupt pending delete registry must fail closed without overwriting existing entries
    pending_path = Path(vector_store_service.persist_dir) / PENDING_DELETES_FILENAME
    backup_text = pending_path.read_text(encoding="utf-8") if pending_path.exists() else None
    try:
        pending_path.write_text("{corrupt-json", encoding="utf-8")
        assert vector_store_service.delete_collection(absent_col) is False
        assert pending_path.read_text(encoding="utf-8") == "{corrupt-json"
    finally:
        if backup_text is None:
            pending_path.unlink(missing_ok=True)
        else:
            pending_path.write_text(backup_text, encoding="utf-8")


def test_chroma_partial_delete_preserves_tombstone_and_retries_cleanly():
    with tempfile.TemporaryDirectory() as tmpdir:
        doc_file = os.path.join(tmpdir, "partial.txt")
        Path(doc_file).write_text("content to delete")

        db = SessionLocal()
        try:
            user = _create_user(db, "partial_del")
            col_name = f"infra_partial_{uuid.uuid4().hex[:8]}"
            col = vector_store_service.get_or_create_collection(col_name)
            col.add(
                ids=["p1"],
                embeddings=[[0.2, 0.3, 0.4]],
                documents=["partial vector"],
            )
            exists_before, seg_ids, _ = vector_store_service._read_catalog_state(col_name)
            assert exists_before is True and len(seg_ids) == 1
            seg_dir = Path(vector_store_service.persist_dir) / seg_ids[0]
            assert seg_dir.exists()

            doc = _create_doc(db, user.id, doc_file, DOCUMENT_STATUS_DELETING, col_name)
            doc_id = doc.id

            # Attempt 1: simulate ChromaDB 0.4.24 partial failure (catalog deleted, segment step raises)
            real_delete = vector_store_service.client.delete_collection

            def _partial_delete(name):
                real_delete(name=name)
                # Ensure orphaned segment directory exists across both ChromaDB 0.4.24 and 1.5.x
                seg_dir.mkdir(parents=True, exist_ok=True)
                (seg_dir / "header.bin").write_bytes(b"orphaned-segment")
                raise OSError("simulated segment cleanup failure")

            with patch.object(
                vector_store_service.client, "delete_collection", side_effect=_partial_delete
            ):
                try:
                    document_service.delete_document(db, doc)
                    raise AssertionError("Expected RuntimeError on partial ChromaDB failure")
                except RuntimeError:
                    pass

            db.expire_all()
            still_deleting = db.query(Document).filter(Document.id == doc_id).first()
            assert still_deleting is not None
            assert still_deleting.status == DOCUMENT_STATUS_DELETING
            assert seg_dir.exists()
            pending_file = Path(vector_store_service.persist_dir) / PENDING_DELETES_FILENAME
            assert pending_file.exists()
            pending_data = json.loads(pending_file.read_text(encoding="utf-8"))
            assert col_name in pending_data and seg_ids[0] in pending_data[col_name]

            # Attempt 2: catalog is already gone, but segment rmtree fails with OSError -> still retryable
            with patch(
                "app.rag.vectorstore.chroma.shutil.rmtree",
                side_effect=OSError("simulated permission denied"),
            ):
                try:
                    document_service.delete_document(db, still_deleting)
                    raise AssertionError("Expected RuntimeError when segment rmtree fails")
                except RuntimeError:
                    pass

            db.expire_all()
            assert db.query(Document).filter(Document.id == doc_id).first().status == DOCUMENT_STATUS_DELETING
            assert seg_dir.exists()

            # Attempt 3: filesystem recovers -> orphaned segment dir removed, pending cleared, tombstone finalized
            assert document_service.delete_document(db, still_deleting) is True
            db.expire_all()
            assert db.query(Document).filter(Document.id == doc_id).first() is None
            assert not seg_dir.exists()
            assert col_name not in vector_store_service._load_pending_deletes()
        finally:
            db.close()


def test_chroma_never_deletes_active_collection_segments():
    col_a = f"infra_a_{uuid.uuid4().hex[:8]}"
    col_b = f"infra_b_{uuid.uuid4().hex[:8]}"
    try:
        ca = vector_store_service.get_or_create_collection(col_a)
        cb = vector_store_service.get_or_create_collection(col_b)
        ca.add(ids=["a1"], embeddings=[[0.1, 0.2, 0.3]], documents=["a"])
        cb.add(ids=["b1"], embeddings=[[0.4, 0.5, 0.6]], documents=["b"])

        _, segs_b, _ = vector_store_service._read_catalog_state(col_b)
        assert len(segs_b) == 1
        seg_b_dir = Path(vector_store_service.persist_dir) / segs_b[0]
        assert seg_b_dir.exists()

        # Poison pending list for col_a with col_b's active segment UUID
        pending = vector_store_service._load_pending_deletes()
        pending[col_a] = list(segs_b)
        vector_store_service._save_pending_deletes(pending)

        assert vector_store_service.delete_collection(col_a) is True
        # col_b's segment directory and vectors must remain intact
        assert seg_b_dir.exists()
        assert vector_store_service.count_vectors(col_b) == 1
    finally:
        vector_store_service.delete_collection(col_a)
        vector_store_service.delete_collection(col_b)


def test_docker_compose_forwards_secret_key_and_prod_validation():
    compose_text = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "SECRET_KEY=${SECRET_KEY:?" in compose_text

    # SECRET_KEY must not appear in Dockerfile.backend or compose build args
    dockerfile_backend = (PROJECT_ROOT / "infra" / "docker" / "Dockerfile.backend").read_text(
        encoding="utf-8"
    )
    assert "SECRET_KEY" not in dockerfile_backend
    build_args_section = compose_text.split("args:")[1] if "args:" in compose_text else ""
    assert "SECRET_KEY" not in build_args_section

    # Every environment rejects missing/empty/fallback SECRET_KEY without leaking secret values
    secret_candidate = "super-sensitive-do-not-print-12345"
    for env_name in ("production", "development"):
        missing = Settings(ENVIRONMENT=env_name, SECRET_KEY="")
        try:
            validate_secret_key_configuration(missing)
            raise AssertionError(f"Expected RuntimeError for empty {env_name} SECRET_KEY")
        except RuntimeError as err:
            assert missing.INSECURE_FALLBACK_SECRET not in str(err)

        fallback = Settings(
            ENVIRONMENT=env_name,
            SECRET_KEY=Settings().INSECURE_FALLBACK_SECRET,
        )
        try:
            validate_secret_key_configuration(fallback)
            raise AssertionError(f"Expected RuntimeError for fallback {env_name} SECRET_KEY")
        except RuntimeError as err:
            assert fallback.INSECURE_FALLBACK_SECRET not in str(err)

    prod_valid = Settings(ENVIRONMENT="production", SECRET_KEY=secret_candidate)
    validate_secret_key_configuration(prod_valid)

    dev_valid = Settings(ENVIRONMENT="development", SECRET_KEY=secret_candidate)
    validate_secret_key_configuration(dev_valid)


def test_frontend_referrer_policy_and_recovery_fragment_safety():
    index_html = (PROJECT_ROOT / "apps" / "frontend" / "index.html").read_text(encoding="utf-8")
    assert 'content="no-referrer-when-downgrade"' in index_html
    assert 'content="no-referrer"' not in index_html

    # Recovery link must place token strictly in URL fragment (#token=), never query string
    raw_tok = "abc123recoveryTokenXYZ"
    link = build_recovery_url(raw_tok)
    assert f"/reset-password#token={raw_tok}" in link
    assert f"?token=" not in link

    reset_jsx = (PROJECT_ROOT / "apps" / "frontend" / "src" / "pages" / "ResetPassword.jsx").read_text(
        encoding="utf-8"
    )
    assert 'window.history.replaceState(null, "", "/reset-password")' in reset_jsx
    assert "googleInFlightRef" in reset_jsx
    assert "if (cancelled || googleInFlightRef.current) return;" in reset_jsx

    modal_jsx = (
        PROJECT_ROOT
        / "apps"
        / "frontend"
        / "src"
        / "features"
        / "auth"
        / "components"
        / "GoogleAccountModal.jsx"
    ).read_text(encoding="utf-8")
    assert "if (cancelled || inFlightRef.current || isLoadingRef.current) return;" in modal_jsx
    assert "inFlightRef.current = true;" in modal_jsx
    assert "inFlightRef.current = false;" in modal_jsx
    assert "pointer-events-none" in modal_jsx


def test_concurrent_schema_migration_helpers_tolerate_race():
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "race_mig.db"
        temp_engine = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False},
        )
        try:
            with temp_engine.begin() as conn:
                conn.exec_driver_sql(
                    "CREATE TABLE users (id INTEGER PRIMARY KEY, email VARCHAR NOT NULL UNIQUE, "
                    "hashed_password VARCHAR NOT NULL)"
                )
                conn.exec_driver_sql(
                    "CREATE TABLE documents (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, "
                    "filename VARCHAR NOT NULL, file_type VARCHAR NOT NULL, file_size INTEGER NOT NULL, "
                    "file_path VARCHAR NOT NULL, vector_collection_name VARCHAR NOT NULL)"
                )

            errors: list[BaseException] = []
            lock = threading.Lock()
            barrier = threading.Barrier(2)

            def _migrate():
                try:
                    barrier.wait()
                    ensure_users_google_sub_column(temp_engine)
                    ensure_documents_lease_columns(temp_engine)
                    ensure_users_token_version_column(temp_engine)
                except BaseException as exc:
                    with lock:
                        errors.append(exc)

            t1 = threading.Thread(target=_migrate)
            t2 = threading.Thread(target=_migrate)
            t1.start()
            t2.start()
            t1.join()
            t2.join()

            assert not errors, f"Concurrent migration errors: {errors}"
            with temp_engine.connect() as conn:
                insp = inspect(conn)
                user_cols = {c["name"] for c in insp.get_columns("users")}
                doc_cols = {c["name"] for c in insp.get_columns("documents")}
                assert "google_sub" in user_cols
                assert "token_version" in user_cols
                assert "ingestion_job_token" in doc_cols
                assert "lease_expires_at" in doc_cols

            # Also verify duplicate-column DBAPIError fallback explicitly
            from app.db.session import _add_column_if_missing

            class _FakeConn:
                def __init__(self, real_conn):
                    self._real = real_conn
                    self.calls = 0

                def exec_driver_sql(self, sql):
                    self.calls += 1
                    if self.calls == 1:
                        # Simulate another process winning the race before our ALTER
                        raise OperationalError(sql, {}, Exception("duplicate column name: google_sub"))
                    return self._real.exec_driver_sql(sql)

                def __getattr__(self, name):
                    return getattr(self._real, name)

            with temp_engine.connect() as real_conn:
                # Pretend initial inspect said missing, then ALTER raises duplicate column while real schema has it
                fake = _FakeConn(real_conn)
                with patch("app.db.session.inspect") as mock_insp:
                    first_insp = type("I", (), {"get_columns": lambda _self, _t: [{"name": "id"}]})()
                    second_insp = type(
                        "I", (), {"get_columns": lambda _self, _t: [{"name": "id"}, {"name": "google_sub"}]}
                    )()
                    mock_insp.side_effect = [first_insp, second_insp]
                    _add_column_if_missing(fake, "users", "google_sub", "VARCHAR", "sqlite")
        finally:
            temp_engine.dispose()


def test_worker_reconcile_rolls_back_after_failed_tombstone_delete():
    with tempfile.TemporaryDirectory() as tmpdir:
        f1 = os.path.join(tmpdir, "tomb1.txt")
        f2 = os.path.join(tmpdir, "tomb2.txt")
        Path(f1).write_text("one")
        Path(f2).write_text("two")

        db = SessionLocal()
        try:
            user = _create_user(db, "reconcile_rb")
            col1 = f"infra_t1_{uuid.uuid4().hex[:8]}"
            col2 = f"infra_t2_{uuid.uuid4().hex[:8]}"
            d1 = _create_doc(db, user.id, f1, DOCUMENT_STATUS_DELETING, col1)
            d2 = _create_doc(db, user.id, f2, DOCUMENT_STATUS_DELETING, col2)
            d1_id, d2_id = d1.id, d2.id

            real_delete = document_service.delete_document
            calls = {"n": 0}

            def _fail_first_with_dirty_tx(session, doc_obj):
                calls["n"] += 1
                if doc_obj.id == d1_id:
                    # Trigger a failed ORM flush so the session enters an inactive state requiring rollback
                    dup_doc = Document(
                        id=d1_id,
                        user_id=user.id,
                        filename="dup.txt",
                        file_type=".txt",
                        file_size=1,
                        file_path=f1,
                        vector_collection_name=col1,
                    )
                    session.add(dup_doc)
                    try:
                        session.flush()
                    except Exception:
                        assert not session.is_active, "Expected inactive ORM session after failed flush"
                        raise
                    raise RuntimeError("expected duplicate flush failure")
                return real_delete(session, doc_obj)

            with patch.object(
                type(document_service), "delete_document", side_effect=_fail_first_with_dirty_tx
            ):
                reconcile_stale_processing_documents()

            db.expire_all()
            assert db.query(Document).filter(Document.id == d1_id).first() is not None
            assert db.query(Document).filter(Document.id == d2_id).first() is None
            assert not os.path.exists(f2)
        finally:
            db.close()


def test_worker_cleans_up_partial_vectors_of_failed_active_attempt():
    with tempfile.TemporaryDirectory() as tmpdir:
        doc_path = os.path.join(tmpdir, "active_fail.txt")
        Path(doc_path).write_text("--- [Page 1] ---\nSome content written before active attempt fails.")

        db = SessionLocal()
        try:
            user = _create_user(db, "active_fail")
            col_name = f"infra_active_fail_{uuid.uuid4().hex[:8]}"
            doc = _create_doc(db, user.id, doc_path, DOCUMENT_STATUS_PROCESSING, col_name)
            doc_id = doc.id

            orig_add = vector_store_service.add_document_chunks
            state = {"called": False, "written": 0, "pre_failure_vectors": 0}

            def _write_then_fail(**kwargs):
                state["called"] = True
                written = orig_add(**kwargs)
                state["written"] = written
                state["pre_failure_vectors"] = vector_store_service.count_vectors(col_name)
                raise RuntimeError("simulated error after partial vector write")

            with patch(
                "app.workers.ingestion_worker.vector_store_service.add_document_chunks",
                side_effect=_write_then_fail,
            ):
                ingest_document_task(
                    doc_id=doc_id,
                    file_path=doc_path,
                    user_id=user.id,
                    collection_name=col_name,
                    filename="active_fail.txt",
                    ext=".txt",
                    file_size=64,
                    job_token="active-fail-token",
                )

            # Assert partial-write prerequisites outside the worker so failures cannot pass vacuously
            assert state["called"] is True
            assert state["written"] > 0
            assert state["pre_failure_vectors"] > 0

            db.expire_all()
            after = db.query(Document).filter(Document.id == doc_id).first()
            assert after is not None
            assert after.status == DOCUMENT_STATUS_FAILED
            assert vector_store_service.count_vectors(col_name) == 0
        finally:
            db.close()


def test_worker_reconcile_retries_pending_cleanup_for_failed_doc():
    with tempfile.TemporaryDirectory() as tmpdir:
        doc_path = os.path.join(tmpdir, "retry_pending.txt")
        Path(doc_path).write_text("content")
        db = SessionLocal()
        try:
            user = _create_user(db, "retry_pending")
            col_name = f"infra_retry_pend_{uuid.uuid4().hex[:8]}"
            col = vector_store_service.get_or_create_collection(col_name)
            col.add(ids=["r1"], embeddings=[[0.3, 0.4, 0.5]], documents=["retry me"])
            _create_doc(db, user.id, doc_path, DOCUMENT_STATUS_FAILED, col_name)

            # First delete fails mid-way leaving pending cleanup entry
            with patch.object(
                vector_store_service.client,
                "delete_collection",
                side_effect=OSError("transient chroma failure"),
            ):
                assert vector_store_service.delete_collection(col_name) is False

            assert col_name in vector_store_service.list_pending_deletes()

            # Reconciliation retries the pending entry and completes cleanup
            reconcile_stale_processing_documents()
            assert col_name not in vector_store_service.list_pending_deletes()
            assert vector_store_service.count_vectors(col_name) == 0
        finally:
            db.close()


if __name__ == "__main__":
    tests = [
        test_infra_closure_uses_isolated_db_and_blocks_external_embeddings,
        test_chroma_delete_removes_catalog_and_segment_dir,
        test_chroma_delete_already_absent_confirmed_only_when_exact,
        test_chroma_partial_delete_preserves_tombstone_and_retries_cleanly,
        test_chroma_never_deletes_active_collection_segments,
        test_docker_compose_forwards_secret_key_and_prod_validation,
        test_frontend_referrer_policy_and_recovery_fragment_safety,
        test_concurrent_schema_migration_helpers_tolerate_race,
        test_worker_reconcile_rolls_back_after_failed_tombstone_delete,
        test_worker_cleans_up_partial_vectors_of_failed_active_attempt,
        test_worker_reconcile_retries_pending_cleanup_for_failed_doc,
    ]
    for fn in tests:
        print(f"--- Running {fn.__name__} ---")
        fn()
        print(f"✓ {fn.__name__} PASSED")
    print(f"\nALL {len(tests)} INFRASTRUCTURE & SECURITY CLOSURE TESTS PASSED!")
