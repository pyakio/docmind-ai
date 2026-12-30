"""Focused tests for Wave 4B-14:
1. Atomic SQLite email unique-index replacement (real SQLite rollback on CREATE failure).
2. Concurrent legacy bcrypt login hash upgrade (both valid logins succeed; changed password,
   bumped token_version, inactive account, and wrong password remain rejected).
3. Ingestion worker _owns_active_lease releases pooled DB connection before slow indexing/summary.
4. Subprocess timeout termination and reaping helper.
"""

import importlib
import multiprocessing
import sqlite3
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from unittest.mock import patch

import bcrypt
from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.core.config import PROJECT_ROOT, settings
from app.core.security import get_password_hash
from app.db.base import Base
from app.db.models import Document, User
from app.db.session import EMAIL_CI_INDEX_NAME, ensure_users_email_ci_unique_index
from app.schemas.auth import UserLoginSchema
auth_mod = importlib.import_module("app.services.auth_service")
auth_service = auth_mod.auth_service
from app.workers import ingestion_worker
from app.workers.ingestion_worker import _owns_active_lease
from tests.security.test_wave4b8_doc_db_win_lock import _cleanup_subprocess


def _sleep_forever():
    time.sleep(60.0)


def test_wave4b14_uses_isolated_database():
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    prod_db = (PROJECT_ROOT / "data" / "docmind.db").resolve()
    configured_db = Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve()
    assert configured_db == isolated_db.resolve()
    assert configured_db != prod_db


def test_sqlite_atomic_email_index_replacement_rolls_back_on_create_failure():
    """Real SQLite BEGIN IMMEDIATE rolls back DROP INDEX when CREATE UNIQUE INDEX fails."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "atomic_idx.db"
        eng = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        try:
            with eng.begin() as conn:
                conn.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY, email VARCHAR NOT NULL)")
                conn.exec_driver_sql("INSERT INTO users (email) VALUES ('Alice@Example.com')")
                # Legacy LOWER(email) index that triggers replacement
                conn.exec_driver_sql(
                    f"CREATE UNIQUE INDEX {EMAIL_CI_INDEX_NAME} ON users (LOWER(email))"
                )

            # Deny CREATE INDEX via real SQLite C authorizer so DROP executes inside the
            # real transaction and CREATE fails inside SQLite itself.
            real_raw_connection = eng.raw_connection

            def _authorizing_raw_conn():
                rc = real_raw_connection()

                def _deny_create_index(action, arg1, arg2, dbname, source):
                    if action == sqlite3.SQLITE_CREATE_INDEX and arg1 == EMAIL_CI_INDEX_NAME:
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK

                rc.driver_connection.set_authorizer(_deny_create_index)
                return rc

            failed = False
            with patch.object(eng, "raw_connection", side_effect=_authorizing_raw_conn):
                try:
                    ensure_users_email_ci_unique_index(eng)
                except sqlite3.DatabaseError:
                    failed = True
            assert failed, "Expected SQLite authorizer to fail replacement CREATE UNIQUE INDEX"

            # Clear authorizer from the pooled SQLite connection before running normal recovery
            clean_rc = eng.raw_connection()
            try:
                clean_rc.driver_connection.set_authorizer(None)
            finally:
                clean_rc.close()

            # Verify prior unique index AND user data are still completely intact after rollback!
            with eng.connect() as conn:
                row = conn.exec_driver_sql(
                    "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
                    (EMAIL_CI_INDEX_NAME,),
                ).fetchone()
                assert row is not None and "LOWER(email)" in row[0], f"Prior index lost: {row}"
                users = conn.exec_driver_sql("SELECT email FROM users").fetchall()
                assert users == [("Alice@Example.com",)]

            # Verify normal replacement succeeds cleanly and is idempotent
            ensure_users_email_ci_unique_index(eng)
            ensure_users_email_ci_unique_index(eng)
            with eng.connect() as conn:
                row = conn.exec_driver_sql(
                    "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
                    (EMAIL_CI_INDEX_NAME,),
                ).fetchone()
                assert row is not None and "LOWER(TRIM(EMAIL))" in row[0].upper()

            dup_rejected = False
            try:
                with eng.begin() as conn:
                    conn.exec_driver_sql("INSERT INTO users (email) VALUES ('  alice@example.com  ')")
            except IntegrityError:
                dup_rejected = True
            assert dup_rejected, "Replaced index must enforce whitespace+case uniqueness"
        finally:
            eng.dispose()


def test_concurrent_legacy_bcrypt_login_upgrade_accepts_both_valid_and_rejects_changes():
    """When two logins race to upgrade the same legacy bcrypt hash, both valid logins succeed."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "bcrypt_race.db"
        eng = create_engine(
            f"sqlite:///{db_path}",
            poolclass=QueuePool,
            pool_size=2,
            max_overflow=0,
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(bind=eng)
        SL = sessionmaker(autocommit=False, autoflush=False, bind=eng)
        try:
            password = "LegacyPassword!2026"
            legacy_hash = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=4)).decode("utf-8")
            email = f"legacy.{uuid.uuid4().hex[:8]}@example.com"

            s = SL()
            try:
                u = User(
                    full_name="Legacy User",
                    email=email,
                    hashed_password=legacy_hash,
                    is_active=True,
                    password_reset_required=False,
                    token_version=0,
                )
                s.add(u)
                s.commit()
                s.refresh(u)
                user_id = u.id
            finally:
                s.close()

            # Synchronize two logins so both verify the same legacy bcrypt hash before updating
            both_verified = threading.Barrier(2)
            orig_verify = auth_mod.verify_and_update_password
            verify_calls = {"n": 0}
            vlock = threading.Lock()

            def _sync_verify(plain, hashed):
                ok, new_h = orig_verify(plain, hashed)
                # Only synchronize the initial legacy bcrypt check, not the reload re-verification
                if hashed == legacy_hash:
                    with vlock:
                        verify_calls["n"] += 1
                    if verify_calls["n"] <= 2:
                        both_verified.wait(timeout=5.0)
                return ok, new_h

            results: list[tuple[bool, str | None]] = []
            rlock = threading.Lock()
            errors: list[BaseException] = []

            def _do_login(pwd: str):
                db = SL()
                try:
                    usr, err = auth_service.authenticate_user_with_status(
                        db, UserLoginSchema(email=email, password=pwd)
                    )
                    with rlock:
                        results.append((usr is not None, err))
                except BaseException as exc:
                    with rlock:
                        errors.append(exc)
                finally:
                    db.close()

            with patch.object(auth_mod, "verify_and_update_password", side_effect=_sync_verify):
                t1 = threading.Thread(target=_do_login, args=(password,))
                t2 = threading.Thread(target=_do_login, args=(password,))
                t1.start()
                t2.start()
                t1.join(timeout=10.0)
                t2.join(timeout=10.0)

            assert not errors, f"Concurrent login errors: {errors}"
            assert results == [(True, None), (True, None)], (
                f"Both concurrent valid legacy logins must succeed: {results}"
            )

            # Confirm hash was upgraded to PBKDF2 and invalid password is rejected
            s = SL()
            try:
                u_after = s.query(User).filter(User.id == user_id).first()
                assert not u_after.hashed_password.startswith("$2")
                usr_bad, err_bad = auth_service.authenticate_user_with_status(
                    s, UserLoginSchema(email=email, password="WrongPassword!2026")
                )
                assert usr_bad is None and err_bad == "invalid_credentials"

                # Reset user back to legacy bcrypt to test concurrent password change (bumped token_version)
                u_after.hashed_password = legacy_hash
                u_after.token_version = 0
                s.commit()
            finally:
                s.close()

            # Simulate concurrent password reset occurring between verify and conditional UPDATE
            def _verify_then_reset(plain, hashed):
                ok, new_h = orig_verify(plain, hashed)
                if hashed == legacy_hash:
                    r_db = SL()
                    try:
                        row = r_db.query(User).filter(User.id == user_id).first()
                        row.hashed_password = get_password_hash("ResetPassword!2026")
                        row.token_version = 1
                        r_db.commit()
                    finally:
                        r_db.close()
                return ok, new_h

            s = SL()
            try:
                with patch.object(auth_mod, "verify_and_update_password", side_effect=_verify_then_reset):
                    usr_stale, err_stale = auth_service.authenticate_user_with_status(
                        s, UserLoginSchema(email=email, password=password)
                    )
                assert usr_stale is None and err_stale == "invalid_credentials"
            finally:
                s.close()

            # Simulate concurrent deactivation
            s = SL()
            try:
                u_reset = s.query(User).filter(User.id == user_id).first()
                u_reset.hashed_password = legacy_hash
                u_reset.token_version = 0
                u_reset.is_active = True
                s.commit()
            finally:
                s.close()

            def _verify_then_deactivate(plain, hashed):
                ok, new_h = orig_verify(plain, hashed)
                if hashed == legacy_hash:
                    r_db = SL()
                    try:
                        row = r_db.query(User).filter(User.id == user_id).first()
                        row.is_active = False
                        r_db.commit()
                    finally:
                        r_db.close()
                return ok, new_h

            s = SL()
            try:
                with patch.object(auth_mod, "verify_and_update_password", side_effect=_verify_then_deactivate):
                    usr_inact, err_inact = auth_service.authenticate_user_with_status(
                        s, UserLoginSchema(email=email, password=password)
                    )
                assert usr_inact is None and err_inact == "invalid_credentials"
            finally:
                s.close()
        finally:
            eng.dispose()


def test_ingestion_owns_active_lease_releases_pool_connection():
    """_owns_active_lease releases the QueuePool connection before returning for slow work."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "lease_pool.db"
        eng = create_engine(
            f"sqlite:///{db_path}",
            poolclass=QueuePool,
            pool_size=1,
            max_overflow=0,
            pool_timeout=1.5,
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(bind=eng)
        SL = sessionmaker(autocommit=False, autoflush=False, bind=eng)

        active_conns: set[int] = set()
        lock = threading.Lock()

        def _on_checkout(_d, rec, _p):
            with lock:
                active_conns.add(id(rec))

        def _on_checkin(_d, rec):
            with lock:
                active_conns.discard(id(rec))

        event.listen(eng, "checkout", _on_checkout)
        event.listen(eng, "checkin", _on_checkin)
        try:
            s = SL()
            try:
                user = User(
                    full_name="Lease User",
                    email=f"lease.{uuid.uuid4().hex[:8]}@example.com",
                    hashed_password=get_password_hash("StrongPass!2026"),
                    is_active=True,
                    password_reset_required=False,
                )
                s.add(user)
                s.commit()
                s.refresh(user)
                col_name = f"col_lease_{uuid.uuid4().hex[:8]}"
                doc = Document(
                    user_id=user.id,
                    filename="lease.txt",
                    file_type=".txt",
                    file_size=12,
                    file_path=str(Path(tmpdir) / "lease.txt"),
                    chunk_count=0,
                    vector_collection_name=col_name,
                    status="processing",
                    ingestion_job_token="tok_valid",
                )
                s.add(doc)
                s.commit()
                s.refresh(doc)
                doc_id, user_id = doc.id, user.id
            finally:
                s.close()

            worker_db = SL()
            try:
                # 1. Valid lease returns True AND immediately checks connection back into QueuePool
                assert _owns_active_lease(worker_db, doc_id, user_id, col_name, "tok_valid") is True
                assert not worker_db.in_transaction()
                with lock:
                    assert len(active_conns) == 0, f"Pool connection still checked out: {active_conns}"

                # 2. A concurrent session can immediately acquire the sole pool slot & revoke the lease
                other_db = SL()
                try:
                    d_row = other_db.query(Document).filter(Document.id == doc_id).first()
                    d_row.ingestion_job_token = "tok_superseded"
                    other_db.commit()
                finally:
                    other_db.close()

                # 3. Worker detects lost lease AND still releases pool connection
                assert _owns_active_lease(worker_db, doc_id, user_id, col_name, "tok_valid") is False
                assert not worker_db.in_transaction()
                with lock:
                    assert len(active_conns) == 0
            finally:
                worker_db.close()

            # 4. Full worker path checks out 0 connections during slow indexing and summary calls
            s = SL()
            try:
                d = s.query(Document).filter(Document.id == doc_id).first()
                d.ingestion_job_token = None
                d.status = "processing"
                s.commit()
            finally:
                s.close()

            Path(tmpdir, "lease.txt").write_text("--- [Page 1] ---\nSome lease test text.")
            observed: dict[str, int] = {}

            def _slow_index(**_kwargs):
                with lock:
                    observed["during_index"] = len(active_conns)
                return 1

            def _slow_summary(**_kwargs):
                with lock:
                    observed["during_summary"] = len(active_conns)
                return {"summary": "ok"}

            with (
                patch.object(ingestion_worker, "SessionLocal", SL),
                patch.object(ingestion_worker.vector_store_service, "add_document_chunks", side_effect=_slow_index),
                patch.object(ingestion_worker.rag_engine, "generate_auto_summary", side_effect=_slow_summary),
            ):
                ingestion_worker.ingest_document_task(
                    doc_id=doc_id,
                    file_path=str(Path(tmpdir) / "lease.txt"),
                    user_id=user_id,
                    collection_name=col_name,
                    filename="lease.txt",
                    ext=".txt",
                    file_size=36,
                )
            assert observed == {"during_index": 0, "during_summary": 0}, f"Connection leaked: {observed}"
            with lock:
                assert len(active_conns) == 0
        finally:
            event.remove(eng, "checkout", _on_checkout)
            event.remove(eng, "checkin", _on_checkin)
            eng.dispose()


def test_cleanup_subprocess_terminates_and_reaps_timed_out_child():
    """_cleanup_subprocess terminates and reaps a hung child process on timeout."""
    ctx = multiprocessing.get_context("spawn")
    proc = ctx.Process(target=_sleep_forever)
    proc.start()
    try:
        timed_out, exit_code = _cleanup_subprocess(proc, timeout=0.2)
        assert timed_out is True
        assert exit_code is not None and exit_code != 0
    finally:
        # Ensure nothing lingers if an assertion failed
        try:
            if proc.pid is not None and proc.is_alive():
                proc.kill()
                proc.join(timeout=2.0)
        except ValueError:
            pass  # Already closed cleanly by _cleanup_subprocess


if __name__ == "__main__":
    tests = [
        test_wave4b14_uses_isolated_database,
        test_sqlite_atomic_email_index_replacement_rolls_back_on_create_failure,
        test_concurrent_legacy_bcrypt_login_upgrade_accepts_both_valid_and_rejects_changes,
        test_ingestion_owns_active_lease_releases_pool_connection,
        test_cleanup_subprocess_terminates_and_reaps_timed_out_child,
    ]
    for fn in tests:
        fn()
        print(f"✓ {fn.__name__} PASSED")
    print(f"ALL {len(tests)} WAVE 4B-14 TESTS PASSED!")
