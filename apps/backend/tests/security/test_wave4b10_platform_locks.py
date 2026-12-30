"""Focused tests for Wave 4B-10 Task 1 (PostgreSQL email-index advisory lock)."""

import contextlib
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import time
from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.core.config import PROJECT_ROOT, settings
from app.db import session as session_mod
from app.db.session import (
    EMAIL_CI_INDEX_NAME,
    _PG_EMAIL_CI_INDEX_LOCK_KEY,
    ensure_users_email_ci_unique_index,
)


def test_wave4b10_uses_isolated_database():
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    prod_db = (PROJECT_ROOT / "data" / "docmind.db").resolve()
    configured_db = Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve()
    assert configured_db == isolated_db.resolve()
    assert configured_db != prod_db


def test_pg_email_ci_index_acquires_advisory_lock_before_catalog_check():
    """On PostgreSQL dialect, pg_advisory_xact_lock runs before pg_indexes check."""
    executed: list[tuple[str, object]] = []

    class _FakeResult:
        def __init__(self, scalar_val=None, row_val=None):
            self._scalar_val = scalar_val
            self._row_val = row_val

        def scalar(self):
            return self._scalar_val

        def fetchone(self):
            return self._row_val

        def fetchall(self):
            return []

    class _FakeConn:
        def execute(self, stmt, params=None):
            sql = str(stmt)
            executed.append((sql, params))
            if "SELECT id, email FROM users" in sql:
                return _FakeResult(scalar_val=0, row_val=None)
            if "COUNT(DISTINCT LOWER(TRIM(email)))" in sql:
                return _FakeResult(scalar_val=0)
            if "pg_indexes" in sql:
                return _FakeResult(row_val=None)
            return _FakeResult()

        def exec_driver_sql(self, sql, params=None):
            executed.append((sql, params))
            return _FakeResult()

    class _FakeEngine:
        dialect = SimpleNamespace(name="postgresql")

        @contextlib.contextmanager
        def begin(self):
            yield _FakeConn()

    fake_inspector = SimpleNamespace(has_table=lambda name: name == "users")
    with patch.object(session_mod, "inspect", return_value=fake_inspector):
        ensure_users_email_ci_unique_index(_FakeEngine())

    statements = [s for s, _ in executed]
    lock_idx = next(i for i, s in enumerate(statements) if "pg_advisory_xact_lock" in s)
    pg_idx = next(i for i, s in enumerate(statements) if "pg_indexes" in s)
    create_idx = next(i for i, s in enumerate(statements) if "CREATE UNIQUE INDEX" in s)

    assert lock_idx < pg_idx < create_idx, f"Unexpected statement order: {statements}"
    assert executed[lock_idx][1] == {"key": _PG_EMAIL_CI_INDEX_LOCK_KEY}


def test_sqlite_email_ci_index_behavior_unchanged_and_no_advisory_lock():
    """SQLite path stays idempotent, enforces uniqueness, and never emits PG advisory lock."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "email_ci.db"
        eng = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        sql_seen: list[str] = []

        def _cap(conn, cursor, statement, parameters, context, executemany):
            sql_seen.append(statement)

        event.listen(eng, "before_cursor_execute", _cap)
        try:
            with eng.begin() as conn:
                conn.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY, email VARCHAR NOT NULL)")
                conn.exec_driver_sql("INSERT INTO users (email) VALUES ('Alice@Example.com')")

            # First and repeated calls succeed without pg_advisory_xact_lock
            ensure_users_email_ci_unique_index(eng)
            ensure_users_email_ci_unique_index(eng)
            assert not any("pg_advisory_xact_lock" in s for s in sql_seen)

            with eng.connect() as conn:
                row = conn.exec_driver_sql(
                    "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
                    (EMAIL_CI_INDEX_NAME,),
                ).fetchone()
                assert row is not None and "UNIQUE" in row[0].upper()

            # Duplicate case/whitespace email must be rejected specifically by IntegrityError
            rejected = False
            try:
                with eng.begin() as conn:
                    conn.exec_driver_sql("INSERT INTO users (email) VALUES ('  alice@example.com  ')")
            except IntegrityError:
                rejected = True
            assert rejected, "Expected unique index to reject case/whitespace duplicate with IntegrityError"
        finally:
            event.remove(eng, "before_cursor_execute", _cap)
            eng.dispose()


def _skip_test(reason: str):
    try:
        import pytest
    except ImportError:
        return f"SKIPPED ({reason})"
    pytest.skip(reason)


def test_live_postgresql_concurrent_startup_index_creation():
    """Live PostgreSQL integration check (skipped/UNVERIFIED when no PG URL is configured)."""
    pg_url = (os.environ.get("TEST_POSTGRES_URL") or "").strip()
    if not pg_url:
        return _skip_test("UNVERIFIED: TEST_POSTGRES_URL not configured / PostgreSQL unavailable")

    import threading

    eng = create_engine(
        pg_url,
        connect_args={
            "connect_timeout": 5,
            "options": "-c statement_timeout=5000 -c lock_timeout=5000",
        },
    )
    try:
        with eng.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE IF NOT EXISTS users (id SERIAL PRIMARY KEY, email VARCHAR NOT NULL)")
            conn.exec_driver_sql(f"DROP INDEX IF EXISTS {EMAIL_CI_INDEX_NAME}")

        barrier = threading.Barrier(4)
        errors: list[BaseException] = []
        completed: list[int] = []
        lock = threading.Lock()

        def _worker(worker_id: int):
            try:
                barrier.wait(timeout=5.0)
                ensure_users_email_ci_unique_index(eng)
                with lock:
                    completed.append(worker_id)
            except BaseException as exc:
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(i,), daemon=True) for i in range(4)]
        for t in threads:
            t.start()
        deadline = time.monotonic() + 15.0
        for t in threads:
            remaining = max(0.0, deadline - time.monotonic())
            t.join(timeout=remaining)
        still_alive = [i for i, t in enumerate(threads) if t.is_alive()]
        assert not still_alive, f"Startup workers did not finish before timeout: {still_alive}"
        assert not errors, f"Concurrent PG index creation failed: {errors}"
        assert sorted(completed) == [0, 1, 2, 3], f"Expected all 4 workers to complete, got {completed}"

        with eng.connect() as conn:
            rows = conn.exec_driver_sql(
                "SELECT indexname FROM pg_indexes WHERE tablename='users' AND indexname=%s",
                (EMAIL_CI_INDEX_NAME,),
            ).fetchall()
            assert len(rows) == 1
    finally:
        eng.dispose()


if __name__ == "__main__":
    tests = [
        test_wave4b10_uses_isolated_database,
        test_pg_email_ci_index_acquires_advisory_lock_before_catalog_check,
        test_sqlite_email_ci_index_behavior_unchanged_and_no_advisory_lock,
        test_live_postgresql_concurrent_startup_index_creation,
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
    print(f"WAVE 4B-10 SUMMARY: {passed} PASSED, {skipped} SKIPPED!")
