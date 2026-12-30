"""Focused tests for Wave 4B-12: PostgreSQL reflected TRIM(BOTH FROM email) syntax."""

import contextlib
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine, event

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.core.config import PROJECT_ROOT, settings
from app.db import session as session_mod
from app.db.session import (
    _index_covers_lower_trim_email,
    ensure_users_email_ci_unique_index,
)


def test_wave4b12_uses_isolated_database():
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    prod_db = (PROJECT_ROOT / "data" / "docmind.db").resolve()
    configured_db = Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve()
    assert configured_db == isolated_db.resolve()
    assert configured_db != prod_db


def test_index_regex_accepts_valid_sqlite_and_pg_forms_and_rejects_others():
    valid_forms = [
        "CREATE UNIQUE INDEX ux_users_email_lower ON users (LOWER(TRIM(email)))",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_users_email_lower ON users (LOWER(TRIM(email)))",
        'CREATE UNIQUE INDEX "ux_users_email_lower" ON "users" (LOWER(TRIM("email")))',
        "CREATE UNIQUE INDEX ux_users_email_lower ON public.users USING btree (lower(btrim((email)::text)))",
        "CREATE UNIQUE INDEX ux_users_email_lower ON public.users USING btree (lower(btrim(email)))",
        "CREATE UNIQUE INDEX ux_users_email_lower ON public.users USING btree (lower(TRIM(BOTH FROM email)))",
        "CREATE UNIQUE INDEX ux_users_email_lower ON public.users USING btree (lower(TRIM(BOTH FROM (email)::text)))",
        "CREATE UNIQUE INDEX ux_users_email_lower ON public.users USING btree (LOWER(TRIM(BOTH FROM \"email\")))",
    ]
    for sql in valid_forms:
        assert _index_covers_lower_trim_email(sql), f"Expected valid form to match: {sql}"

    invalid_forms = [
        "CREATE INDEX ux_users_email_lower ON users (LOWER(TRIM(email)))",
        "CREATE UNIQUE INDEX ux_users_email_lower ON users (LOWER(email))",
        "CREATE UNIQUE INDEX ux_users_email_lower ON users (LOWER(TRIM(email)), id)",
        "CREATE UNIQUE INDEX ux_users_email_lower ON users (LOWER(TRIM(email))) WHERE is_active = true",
        "CREATE UNIQUE INDEX ux_users_email_lower ON users (LOWER(TRIM(LEADING FROM email)))",
        "CREATE UNIQUE INDEX ux_users_email_lower ON users (LOWER(TRIM(TRAILING FROM email)))",
        "CREATE UNIQUE INDEX ux_users_email_lower ON users (LOWER(TRIM('x' FROM email)))",
        "CREATE UNIQUE INDEX ux_users_email_lower ON public.users USING btree (lower(btrim(BOTH FROM email)))",
        "CREATE UNIQUE INDEX ux_users_email_lower ON users (LOWER(TRIM((email)))",
        "CREATE UNIQUE INDEX ux_users_email_lower ON other_table (LOWER(TRIM(email)))",
    ]
    for sql in invalid_forms:
        assert not _index_covers_lower_trim_email(sql), f"Expected invalid form to be rejected: {sql}"


def test_pg_reflected_trim_both_from_skips_rebuild():
    """Repeated startup on PG 14+/15+ reflected TRIM(BOTH FROM ...) must not DROP/recreate index."""
    for reflected_sql in (
        "CREATE UNIQUE INDEX ux_users_email_lower ON public.users USING btree (lower(TRIM(BOTH FROM email)))",
        "CREATE UNIQUE INDEX ux_users_email_lower ON public.users USING btree (lower(TRIM(BOTH FROM (email)::text)))",
    ):
        executed: list[str] = []

        class _FakeResult:
            def __init__(self, scalar_val=None, row_val=None):
                self._scalar_val = scalar_val
                self._row_val = row_val

            def scalar(self):
                return self._scalar_val

            def fetchone(self):
                return self._row_val

        class _FakeConn:
            def execute(self, stmt, params=None):
                sql = str(stmt)
                executed.append(sql)
                if "COUNT(DISTINCT LOWER(TRIM(email)))" in sql:
                    return _FakeResult(scalar_val=0)
                if "pg_indexes" in sql:
                    return _FakeResult(row_val=(reflected_sql,))
                return _FakeResult()

            def exec_driver_sql(self, sql, params=None):
                executed.append(sql)
                return _FakeResult()

        class _FakeEngine:
            dialect = SimpleNamespace(name="postgresql")

            @contextlib.contextmanager
            def begin(self):
                yield _FakeConn()

        fake_inspector = SimpleNamespace(has_table=lambda name: name == "users")
        with patch.object(session_mod, "inspect", return_value=fake_inspector):
            ensure_users_email_ci_unique_index(_FakeEngine())

        assert not any("DROP INDEX" in s.upper() for s in executed), (
            f"Unexpected index drop for reflected PG SQL: {reflected_sql} -> {executed}"
        )
        assert not any("CREATE UNIQUE INDEX" in s.upper() for s in executed), (
            f"Unexpected index rebuild for reflected PG SQL: {reflected_sql} -> {executed}"
        )


def test_sqlite_repeated_init_does_not_rebuild_email_index():
    """Repeated SQLite initialization must recognize its own index and avoid DROP/CREATE."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "sqlite_trim_idemp.db"
        eng = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        sql_seen: list[str] = []

        def _cap(conn, cursor, statement, parameters, context, executemany):
            sql_seen.append(statement)

        try:
            with eng.begin() as conn:
                conn.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY, email VARCHAR NOT NULL)")
            ensure_users_email_ci_unique_index(eng)

            event.listen(eng, "before_cursor_execute", _cap)
            ensure_users_email_ci_unique_index(eng)
            assert not any("DROP INDEX" in s.upper() for s in sql_seen), sql_seen
            assert not any("CREATE UNIQUE INDEX" in s.upper() for s in sql_seen), sql_seen
        finally:
            if event.contains(eng, "before_cursor_execute", _cap):
                event.remove(eng, "before_cursor_execute", _cap)
            eng.dispose()


if __name__ == "__main__":
    tests = [
        test_wave4b12_uses_isolated_database,
        test_index_regex_accepts_valid_sqlite_and_pg_forms_and_rejects_others,
        test_pg_reflected_trim_both_from_skips_rebuild,
        test_sqlite_repeated_init_does_not_rebuild_email_index,
    ]
    for fn in tests:
        fn()
        print(f"✓ {fn.__name__} PASSED")
    print(f"WAVE 4B-12 SUMMARY: {len(tests)} PASSED, 0 SKIPPED!")
