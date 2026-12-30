"""Focused regression tests for Wave 4B-16:
1. FRONTEND_BASE_URL rejects trailing '#' and '?' delimiters (empty fragment/query).
2. PostgreSQL ux_users_email_lower index lookup is scoped to the resolved `users` relation OID.
"""

import contextlib
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.core.config import PROJECT_ROOT, Settings, settings, validate_email_configuration
from app.db import session as session_mod
from app.db.session import ensure_users_email_ci_unique_index


def test_wave4b16_uses_isolated_database():
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    prod_db = (PROJECT_ROOT / "data" / "docmind.db").resolve()
    configured_db = Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve()
    assert configured_db == isolated_db.resolve()
    assert configured_db != prod_db


def test_frontend_base_url_rejects_trailing_query_and_fragment_delimiters():
    for bad_url in (
        "https://app.example.com/#",
        "https://app.example.com#",
        "https://app.example.com/?",
        "https://app.example.com?",
        "https://app.example.com/?next=/home",
        "https://app.example.com/#section",
    ):
        cfg = Settings(
            ENVIRONMENT="production",
            EMAIL_PROVIDER="resend",
            EMAIL_FROM_ADDRESS="noreply@example.com",
            RESEND_API_KEY="re_test_key",
            FRONTEND_BASE_URL=bad_url,
        )
        rejected = False
        try:
            validate_email_configuration(cfg)
        except RuntimeError as exc:
            rejected = "FRONTEND_BASE_URL" in str(exc)
        assert rejected, f"Expected FRONTEND_BASE_URL to be rejected: {bad_url}"

    for good_url in (
        "https://app.example.com",
        "https://app.example.com/",
        "https://app.example.com/subpath",
    ):
        cfg = Settings(
            ENVIRONMENT="production",
            EMAIL_PROVIDER="resend",
            EMAIL_FROM_ADDRESS="noreply@example.com",
            RESEND_API_KEY="re_test_key",
            FRONTEND_BASE_URL=good_url,
        )
        validate_email_configuration(cfg)


def test_pg_email_index_lookup_scoped_to_resolved_users_relation():
    executed: list[str] = []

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
            sql = " ".join(str(stmt).split())
            executed.append(sql)
            if "SELECT id, email FROM users" in sql:
                return _FakeResult(scalar_val=0, row_val=None)
            if "COUNT(DISTINCT LOWER(TRIM(email)))" in sql:
                return _FakeResult(scalar_val=0)
            if "pg_indexes" in sql:
                # Verify query scopes strictly to active `users` table OID (never bare tablename)
                assert "to_regclass('users')" in sql, f"Unscoped pg_indexes query: {sql}"
                assert "pg_namespace" in sql and "pg_class" in sql
                return _FakeResult(row_val=None)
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

    assert any("to_regclass('users')" in s for s in executed)
    assert any("CREATE UNIQUE INDEX" in s.upper() for s in executed)


if __name__ == "__main__":
    tests = [
        test_wave4b16_uses_isolated_database,
        test_frontend_base_url_rejects_trailing_query_and_fragment_delimiters,
        test_pg_email_index_lookup_scoped_to_resolved_users_relation,
    ]
    for fn in tests:
        fn()
        print(f"✓ {fn.__name__} PASSED")
    print(f"ALL {len(tests)} WAVE 4B-16 TESTS PASSED!")
