"""Regression tests for Wave 2 password security remediation (CWE-187).

Uses the shared isolated temporary test database; never modifies data/docmind.db.
Never logs or prints plaintext passwords or password hashes.
"""

import logging
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from unittest.mock import patch

import bcrypt as bcrypt_lib
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.core.config import PROJECT_ROOT, Settings, settings
from app.core.security import (
    PBKDF2_SHA256_ROUNDS,
    create_access_token,
    get_password_hash,
    login_rate_limiter,
    register_rate_limiter,
    verify_and_update_password,
    verify_password,
)
from app.db.models import User
from app.db.session import (
    EMAIL_CI_INDEX_NAME,
    LEGACY_JWT_REVOCATION_MIGRATION_ID,
    PASSWORD_RESET_MIGRATION_ID,
    SCHEMA_MIGRATIONS_TABLE,
    SessionLocal,
    ensure_legacy_jwt_revocation_migration,
    ensure_users_email_ci_unique_index,
    ensure_users_password_reset_required_column,
)
from app.main import app

DEV_OPT_IN_CONSOLE = Settings(
    ENVIRONMENT="development",
    EMAIL_PROVIDER="console",
    DEV_LOG_RECOVERY_LINKS=True,
)

client = TestClient(app)


def _register_and_login(password: str, prefix: str) -> tuple[str, dict]:
    email = f"{prefix}_{uuid.uuid4().hex[:8]}@example.com"
    reg = client.post(
        "/api/v1/auth/register",
        json={"full_name": "Password Tester", "email": email, "password": password},
    )
    assert reg.status_code == 201, reg.text
    return email, reg.json()


def test_password_security_uses_isolated_database():
    """Verify this suite runs exclusively against an isolated temp DB."""
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    prod_db = (PROJECT_ROOT / "data" / "docmind.db").resolve()
    configured_db = Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve()
    assert configured_db == isolated_db.resolve()
    assert configured_db != prod_db


def test_90_char_password_exact_prefix_and_wrong_suffix():
    """90-char password accepts exact match, rejects 72-char prefix and wrong suffix."""
    login_rate_limiter.reset()
    register_rate_limiter.reset()
    prefix_72 = "A" * 72
    full_pw = prefix_72 + "SECRET_SUFFIX_90!!"
    assert len(full_pw) == 90

    email, reg_data = _register_and_login(full_pw, "pw90")
    assert reg_data["access_token"]

    # 1. Exact 90-character password succeeds
    ok = client.post("/api/v1/auth/login", json={"email": email, "password": full_pw})
    assert ok.status_code == 200, ok.text

    # 2. 72-character prefix only rejected
    r_prefix = client.post("/api/v1/auth/login", json={"email": email, "password": prefix_72})
    assert r_prefix.status_code == 401, r_prefix.text

    # 3. Correct 72-char prefix with wrong suffix rejected
    r_wrong = client.post(
        "/api/v1/auth/login", json={"email": email, "password": prefix_72 + "WRONG_SUFFIX_12345"}
    )
    assert r_wrong.status_code == 401, r_wrong.text


def test_128_char_password_and_over_limit_validation():
    """128-char password succeeds; 127-char prefix, mutated suffix, and 129-char fail."""
    login_rate_limiter.reset()
    register_rate_limiter.reset()
    full_128 = ("K" * 100) + ("Z" * 28)
    assert len(full_128) == 128

    email, _ = _register_and_login(full_128, "pw128")
    assert client.post("/api/v1/auth/login", json={"email": email, "password": full_128}).status_code == 200
    assert client.post("/api/v1/auth/login", json={"email": email, "password": full_128[:127]}).status_code == 401
    assert client.post("/api/v1/auth/login", json={"email": email, "password": full_128[:-1] + "Q"}).status_code == 401

    # Matching max_length=128 on both register and login schemas
    over_128 = "M" * 129
    reg_over = client.post(
        "/api/v1/auth/register",
        json={"full_name": "Over", "email": f"over_{uuid.uuid4().hex[:6]}@example.com", "password": over_128},
    )
    assert reg_over.status_code == 422
    login_over = client.post("/api/v1/auth/login", json={"email": email, "password": over_128})
    assert login_over.status_code == 422


def test_multibyte_utf8_passwords_over_72_bytes():
    """Unicode passwords exceeding 72 UTF-8 bytes work cleanly without truncation."""
    login_rate_limiter.reset()
    register_rate_limiter.reset()

    # 90 chars / 180 UTF-8 bytes
    pw_latin = "é" * 72 + "ñ" * 18
    assert len(pw_latin) == 90
    assert len(pw_latin.encode("utf-8")) > 72
    email1, _ = _register_and_login(pw_latin, "utf8_latin")
    assert client.post("/api/v1/auth/login", json={"email": email1, "password": pw_latin}).status_code == 200
    assert client.post("/api/v1/auth/login", json={"email": email1, "password": "é" * 72}).status_code == 401
    assert client.post("/api/v1/auth/login", json={"email": email1, "password": "é" * 72 + "ö" * 18}).status_code == 401

    # 30 chars / 120 UTF-8 bytes (accepted even though < 72 chars and > 72 bytes)
    pw_emoji = "🔐" * 30
    assert len(pw_emoji) == 30
    assert len(pw_emoji.encode("utf-8")) == 120
    email2, _ = _register_and_login(pw_emoji, "utf8_emoji")
    assert client.post("/api/v1/auth/login", json={"email": email2, "password": pw_emoji}).status_code == 200
    assert client.post("/api/v1/auth/login", json={"email": email2, "password": "🔐" * 29}).status_code == 401


def test_existing_pbkdf2_account_login_and_no_downgrade():
    """Active PBKDF2 accounts verify full password and never downgrade to bcrypt."""
    login_rate_limiter.reset()
    pw = "RegularPbkdf2Password2026!"
    db = SessionLocal()
    try:
        email = f"pbkdf2_{uuid.uuid4().hex[:8]}@example.com"
        stored = get_password_hash(pw)
        assert stored.startswith("$pbkdf2-sha256$")
        user = User(
            full_name="PBKDF2 User",
            email=email,
            hashed_password=stored,
            password_reset_required=False,
        )
        db.add(user)
        db.commit()
        user_id = user.id

        resp = client.post("/api/v1/auth/login", json={"email": email, "password": pw})
        assert resp.status_code == 200, resp.text
        db.expire_all()
        refreshed = db.query(User).filter(User.id == user_id).first()
        assert refreshed.hashed_password.startswith("$pbkdf2-sha256$")
    finally:
        db.close()


def test_legacy_bcrypt_verify_reject_over_72_bytes_and_upgrade_to_pbkdf2():
    """Legacy bcrypt hashes verify directly via bcrypt, reject >72 UTF-8 bytes, and upgrade to PBKDF2."""
    login_rate_limiter.reset()
    pw = "LegacyBcryptPass!2026"
    legacy_hash = bcrypt_lib.hashpw(pw.encode("utf-8"), bcrypt_lib.gensalt(rounds=4)).decode("utf-8")
    assert legacy_hash.startswith("$2")

    # Helper checks: wrong password rejected, >72 UTF-8 bytes rejected (no truncation)
    assert verify_password("WrongBcryptPass!", legacy_hash) is False
    ok_over, upd_over = verify_and_update_password("é" * 40, legacy_hash)  # 80 UTF-8 bytes
    assert ok_over is False and upd_over is None

    db = SessionLocal()
    try:
        email = f"bcrypt_{uuid.uuid4().hex[:8]}@example.com"
        user = User(
            full_name="Legacy Bcrypt User",
            email=email,
            hashed_password=legacy_hash,
            password_reset_required=False,
        )
        db.add(user)
        db.commit()
        user_id = user.id

        # Wrong password -> 401 and hash untouched
        bad = client.post("/api/v1/auth/login", json={"email": email, "password": "WrongPassword!"})
        assert bad.status_code == 401
        db.expire_all()
        assert db.query(User).filter(User.id == user_id).first().hashed_password.startswith("$2")

        # Valid legacy bcrypt login -> 200 and upgraded immediately to PBKDF2-SHA256
        good = client.post("/api/v1/auth/login", json={"email": email, "password": pw})
        assert good.status_code == 200, good.text
        db.expire_all()
        upgraded = db.query(User).filter(User.id == user_id).first().hashed_password
        assert upgraded.startswith("$pbkdf2-sha256$")

        # Subsequent login works against the upgraded PBKDF2 hash
        again = client.post("/api/v1/auth/login", json={"email": email, "password": pw})
        assert again.status_code == 200, again.text
    finally:
        db.close()


def test_legacy_bcrypt_72_byte_suffix_not_silently_truncated():
    """Password >72 UTF-8 bytes cannot authenticate a bcrypt hash formed from its first 72 bytes."""
    prefix_72 = "B" * 72
    hash_of_72 = bcrypt_lib.hashpw(prefix_72.encode("utf-8"), bcrypt_lib.gensalt(rounds=4)).decode("utf-8")
    assert verify_password(prefix_72 + "EXTRA_SUFFIX", hash_of_72) is False


def test_legacy_account_reset_required_blocks_login_without_user_enumeration():
    """Flagged legacy accounts reject password login with 403 only after match, 401 on wrong pw."""
    login_rate_limiter.reset()
    pw = "LegacyTruncatedPrefixPassword!"
    db = SessionLocal()
    try:
        email = f"resetreq_{uuid.uuid4().hex[:8]}@example.com"
        user = User(
            full_name="Flagged Legacy User",
            email=email,
            hashed_password=get_password_hash(pw[:72]),
            password_reset_required=True,
        )
        db.add(user)
        db.commit()
        user_id = user.id

        # Wrong password still returns 401 (no user enumeration)
        r_wrong = client.post("/api/v1/auth/login", json={"email": email, "password": "NotThePassword"})
        assert r_wrong.status_code == 401

        # Matching legacy password is blocked with 403 and no JWT issued
        r_match = client.post("/api/v1/auth/login", json={"email": email, "password": pw})
        assert r_match.status_code == 403, r_match.text
        assert "access_token" not in r_match.text
        assert "reset" in r_match.json()["detail"].lower()

        # Unknown email returns 401 (identical to wrong password)
        r_unknown = client.post(
            "/api/v1/auth/login",
            json={"email": f"missing_{uuid.uuid4().hex[:6]}@example.com", "password": pw},
        )
        assert r_unknown.status_code == 401

        # Stored flag remains intact
        db.expire_all()
        assert db.query(User).filter(User.id == user_id).first().password_reset_required is True
    finally:
        db.close()


def _create_legacy_users_table(engine, rows: list[tuple[str, str, str]]) -> None:
    with engine.begin() as conn:
        conn.exec_driver_sql(
            """
            CREATE TABLE users (
                id INTEGER PRIMARY KEY,
                full_name VARCHAR NOT NULL,
                email VARCHAR NOT NULL UNIQUE,
                hashed_password VARCHAR NOT NULL
            )
            """
        )
        for full_name, email, hashed_pw in rows:
            conn.exec_driver_sql(
                "INSERT INTO users (full_name, email, hashed_password) VALUES (?, ?, ?)",
                (full_name, email, hashed_pw),
            )


def test_password_reset_required_migration_flags_existing_rows_only():
    """Additive migration flags pre-existing rows True, keeps hashes, records marker, defaults new rows False."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "legacy_users.db"
        temp_engine = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False},
        )
        try:
            initial_rows = [
                ("Old1", "old1@example.com", "$pbkdf2-sha256$29000$fake$fake1"),
                ("Old2", "old2@example.com", "$pbkdf2-sha256$29000$fake$fake2"),
            ]
            _create_legacy_users_table(temp_engine, initial_rows)

            ensure_users_password_reset_required_column(temp_engine, settings_obj=DEV_OPT_IN_CONSOLE)
            # Insert a new row after migration -> defaults to False (0)
            with temp_engine.begin() as conn:
                conn.exec_driver_sql(
                    "INSERT INTO users (full_name, email, hashed_password) VALUES "
                    "('NewUser', 'new@example.com', '$pbkdf2-sha256$29000$fake$fake3')"
                )
            # Re-run migration -> idempotent (must NOT flip NewUser to True)
            ensure_users_password_reset_required_column(temp_engine, settings_obj=DEV_OPT_IN_CONSOLE)

            with temp_engine.connect() as conn:
                cols = {c["name"] for c in inspect(conn).get_columns("users")}
                assert "password_reset_required" in cols
                rows = conn.exec_driver_sql(
                    "SELECT email, hashed_password, password_reset_required FROM users ORDER BY id"
                ).fetchall()
                assert rows == [
                    ("old1@example.com", "$pbkdf2-sha256$29000$fake$fake1", 1),
                    ("old2@example.com", "$pbkdf2-sha256$29000$fake$fake2", 1),
                    ("new@example.com", "$pbkdf2-sha256$29000$fake$fake3", 0),
                ]
                markers = {
                    r[0]
                    for r in conn.exec_driver_sql(
                        f"SELECT id FROM {SCHEMA_MIGRATIONS_TABLE}"
                    ).fetchall()
                }
                assert markers == {PASSWORD_RESET_MIGRATION_ID, LEGACY_JWT_REVOCATION_MIGRATION_ID}
        finally:
            temp_engine.dispose()


def test_password_reset_required_migration_fresh_empty_database():
    """Fresh database with column and 0 users records completion marker cleanly and idempotently."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "fresh.db"
        temp_engine = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False},
        )
        try:
            with temp_engine.begin() as conn:
                conn.exec_driver_sql(
                    """
                    CREATE TABLE users (
                        id INTEGER PRIMARY KEY,
                        full_name VARCHAR NOT NULL,
                        email VARCHAR NOT NULL UNIQUE,
                        hashed_password VARCHAR NOT NULL,
                        password_reset_required BOOLEAN NOT NULL DEFAULT 0
                    )
                    """
                )

            ensure_users_password_reset_required_column(temp_engine, settings_obj=DEV_OPT_IN_CONSOLE)
            ensure_users_password_reset_required_column(temp_engine, settings_obj=DEV_OPT_IN_CONSOLE)

            with temp_engine.begin() as conn:
                conn.exec_driver_sql(
                    "INSERT INTO users (full_name, email, hashed_password) VALUES "
                    "('FreshUser', 'fresh@example.com', '$pbkdf2-sha256$29000$fake$fresh')"
                )

            ensure_users_password_reset_required_column(temp_engine, settings_obj=DEV_OPT_IN_CONSOLE)

            with temp_engine.connect() as conn:
                rows = conn.exec_driver_sql(
                    "SELECT email, password_reset_required FROM users"
                ).fetchall()
                assert rows == [("fresh@example.com", 0)]
                markers = conn.exec_driver_sql(
                    f"SELECT id FROM {SCHEMA_MIGRATIONS_TABLE}"
                ).fetchall()
                assert markers == [(PASSWORD_RESET_MIGRATION_ID,)]
        finally:
            temp_engine.dispose()


def test_password_reset_required_migration_rolls_back_after_column_add_failure_and_retries():
    """Failure during UPDATE after ALTER TABLE rolls back DDL completely; retry after clearing succeeds."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "rollback_alter.db"
        temp_engine = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False},
        )
        try:
            _create_legacy_users_table(
                temp_engine,
                [
                    ("Alice", "alice@example.com", "$pbkdf2-sha256$29000$fake$a1"),
                    ("Bob", "bob@example.com", "$pbkdf2-sha256$29000$fake$b1"),
                ],
            )
            with temp_engine.begin() as conn:
                conn.exec_driver_sql(
                    """
                    CREATE TRIGGER fail_on_user_update
                    BEFORE UPDATE ON users
                    BEGIN
                        SELECT RAISE(ABORT, 'simulated failure after alter table');
                    END
                    """
                )

            try:
                ensure_users_password_reset_required_column(temp_engine, settings_obj=DEV_OPT_IN_CONSOLE)
                assert False, "Expected migration to fail when UPDATE raises"
            except Exception as exc:
                assert "simulated failure after alter table" in str(exc)

            # Verify COMPLETE rollback on the real DB schema and rows
            with temp_engine.connect() as conn:
                insp = inspect(conn)
                assert "password_reset_required" not in {c["name"] for c in insp.get_columns("users")}
                assert "token_version" not in {c["name"] for c in insp.get_columns("users")}
                assert not insp.has_table(SCHEMA_MIGRATIONS_TABLE)
                rows = conn.exec_driver_sql(
                    "SELECT email, hashed_password FROM users ORDER BY id"
                ).fetchall()
                assert rows == [
                    ("alice@example.com", "$pbkdf2-sha256$29000$fake$a1"),
                    ("bob@example.com", "$pbkdf2-sha256$29000$fake$b1"),
                ]

            # Remove failure trigger (simulate clean restart) and retry
            with temp_engine.begin() as conn:
                conn.exec_driver_sql("DROP TRIGGER fail_on_user_update")

            ensure_users_password_reset_required_column(temp_engine, settings_obj=DEV_OPT_IN_CONSOLE)

            with temp_engine.connect() as conn:
                insp = inspect(conn)
                assert "password_reset_required" in {c["name"] for c in insp.get_columns("users")}
                rows = conn.exec_driver_sql(
                    "SELECT email, hashed_password, password_reset_required FROM users ORDER BY id"
                ).fetchall()
                assert rows == [
                    ("alice@example.com", "$pbkdf2-sha256$29000$fake$a1", 1),
                    ("bob@example.com", "$pbkdf2-sha256$29000$fake$b1", 1),
                ]
                markers = {
                    r[0]
                    for r in conn.exec_driver_sql(
                        f"SELECT id FROM {SCHEMA_MIGRATIONS_TABLE}"
                    ).fetchall()
                }
                assert markers == {PASSWORD_RESET_MIGRATION_ID, LEGACY_JWT_REVOCATION_MIGRATION_ID}
        finally:
            temp_engine.dispose()


def test_password_reset_required_migration_rolls_back_after_marker_insert_failure_and_retries():
    """Failure inserting completion marker after ALTER+UPDATE rolls back everything cleanly; retry works."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "rollback_marker.db"
        temp_engine = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False},
        )
        try:
            _create_legacy_users_table(
                temp_engine,
                [("Carol", "carol@example.com", "$pbkdf2-sha256$29000$fake$c1")],
            )
            with temp_engine.begin() as conn:
                conn.exec_driver_sql(
                    f"CREATE TABLE {SCHEMA_MIGRATIONS_TABLE} ("
                    "id VARCHAR(128) PRIMARY KEY, applied_at VARCHAR(64) NOT NULL)"
                )
                conn.exec_driver_sql(
                    f"""
                    CREATE TRIGGER fail_on_marker_insert
                    BEFORE INSERT ON {SCHEMA_MIGRATIONS_TABLE}
                    BEGIN
                        SELECT RAISE(ABORT, 'simulated failure after user flagging');
                    END
                    """
                )

            try:
                ensure_users_password_reset_required_column(temp_engine, settings_obj=DEV_OPT_IN_CONSOLE)
                assert False, "Expected migration to fail when marker INSERT raises"
            except Exception as exc:
                assert "simulated failure after user flagging" in str(exc)

            # Column addition, UPDATE, and marker INSERT must all be rolled back
            with temp_engine.connect() as conn:
                insp = inspect(conn)
                assert "password_reset_required" not in {c["name"] for c in insp.get_columns("users")}
                assert "token_version" not in {c["name"] for c in insp.get_columns("users")}
                assert conn.exec_driver_sql(
                    f"SELECT COUNT(*) FROM {SCHEMA_MIGRATIONS_TABLE}"
                ).fetchone()[0] == 0
                rows = conn.exec_driver_sql(
                    "SELECT email, hashed_password FROM users"
                ).fetchall()
                assert rows == [("carol@example.com", "$pbkdf2-sha256$29000$fake$c1")]

            with temp_engine.begin() as conn:
                conn.exec_driver_sql("DROP TRIGGER fail_on_marker_insert")

            ensure_users_password_reset_required_column(temp_engine, settings_obj=DEV_OPT_IN_CONSOLE)

            with temp_engine.connect() as conn:
                rows = conn.exec_driver_sql(
                    "SELECT email, hashed_password, password_reset_required FROM users"
                ).fetchall()
                assert rows == [("carol@example.com", "$pbkdf2-sha256$29000$fake$c1", 1)]
                markers = {
                    r[0]
                    for r in conn.exec_driver_sql(
                        f"SELECT id FROM {SCHEMA_MIGRATIONS_TABLE}"
                    ).fetchall()
                }
                assert markers == {PASSWORD_RESET_MIGRATION_ID, LEGACY_JWT_REVOCATION_MIGRATION_ID}
        finally:
            temp_engine.dispose()


def test_password_reset_required_migration_concurrent_init_consistent():
    """Concurrent startup migrations serialize via SQLite write lock and leave consistent state."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "concurrent.db"
        temp_engine = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False},
        )
        try:
            _create_legacy_users_table(
                temp_engine,
                [
                    ("U1", "u1@example.com", "$pbkdf2-sha256$29000$fake$u1"),
                    ("U2", "u2@example.com", "$pbkdf2-sha256$29000$fake$u2"),
                ],
            )
            barrier = threading.Barrier(4)
            errors: list[Exception] = []
            lock = threading.Lock()

            def runner():
                worker_engine = create_engine(
                    f"sqlite:///{db_path}",
                    connect_args={"check_same_thread": False},
                )
                try:
                    barrier.wait()
                    ensure_users_password_reset_required_column(worker_engine, settings_obj=DEV_OPT_IN_CONSOLE)
                except Exception as exc:
                    with lock:
                        errors.append(exc)
                finally:
                    worker_engine.dispose()

            threads = [threading.Thread(target=runner) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            assert errors == [], f"Unexpected concurrent migration errors: {errors}"

            with temp_engine.begin() as conn:
                conn.exec_driver_sql(
                    "INSERT INTO users (full_name, email, hashed_password) VALUES "
                    "('U3', 'u3@example.com', '$pbkdf2-sha256$29000$fake$u3')"
                )

            with temp_engine.connect() as conn:
                rows = conn.exec_driver_sql(
                    "SELECT email, password_reset_required FROM users ORDER BY id"
                ).fetchall()
                assert rows == [
                    ("u1@example.com", 1),
                    ("u2@example.com", 1),
                    ("u3@example.com", 0),
                ]
                markers = {
                    r[0]
                    for r in conn.exec_driver_sql(
                        f"SELECT id FROM {SCHEMA_MIGRATIONS_TABLE}"
                    ).fetchall()
                }
                assert markers == {PASSWORD_RESET_MIGRATION_ID, LEGACY_JWT_REVOCATION_MIGRATION_ID}
        finally:
            temp_engine.dispose()


def test_password_reset_required_migration_ambiguous_state_fails_safely():
    """Column present with rows but no marker fails safely without flagging rows or writing marker."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "ambiguous.db"
        temp_engine = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False},
        )
        try:
            with temp_engine.begin() as conn:
                conn.exec_driver_sql(
                    """
                    CREATE TABLE users (
                        id INTEGER PRIMARY KEY,
                        full_name VARCHAR NOT NULL,
                        email VARCHAR NOT NULL UNIQUE,
                        hashed_password VARCHAR NOT NULL,
                        password_reset_required BOOLEAN NOT NULL DEFAULT 0
                    )
                    """
                )
                conn.exec_driver_sql(
                    "INSERT INTO users (full_name, email, hashed_password, password_reset_required) VALUES "
                    "('Existing', 'existing@example.com', '$pbkdf2-sha256$29000$fake$ex', 0)"
                )

            try:
                ensure_users_password_reset_required_column(temp_engine, settings_obj=DEV_OPT_IN_CONSOLE)
                assert False, "Expected RuntimeError for ambiguous migration state"
            except RuntimeError as exc:
                msg = str(exc)
                assert "Ambiguous" in msg
                assert PASSWORD_RESET_MIGRATION_ID in msg
                assert SCHEMA_MIGRATIONS_TABLE in msg

            # Verify DB was not modified and marker was NOT written
            with temp_engine.connect() as conn:
                insp = inspect(conn)
                assert not insp.has_table(SCHEMA_MIGRATIONS_TABLE)
                rows = conn.exec_driver_sql(
                    "SELECT email, password_reset_required FROM users"
                ).fetchall()
                assert rows == [("existing@example.com", 0)]
        finally:
            temp_engine.dispose()

    # Also fail safely if marker exists without the column
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "marker_without_col.db"
        temp_engine = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False},
        )
        try:
            _create_legacy_users_table(
                temp_engine,
                [("User", "u@example.com", "$pbkdf2-sha256$29000$fake$x")],
            )
            with temp_engine.begin() as conn:
                conn.exec_driver_sql(
                    f"CREATE TABLE {SCHEMA_MIGRATIONS_TABLE} ("
                    "id VARCHAR(128) PRIMARY KEY, applied_at VARCHAR(64) NOT NULL)"
                )
                conn.exec_driver_sql(
                    f"INSERT INTO {SCHEMA_MIGRATIONS_TABLE} (id, applied_at) VALUES (?, ?)",
                    (PASSWORD_RESET_MIGRATION_ID, "2026-12-23T00:00:00+00:00"),
                )

            try:
                ensure_users_password_reset_required_column(temp_engine, settings_obj=DEV_OPT_IN_CONSOLE)
                assert False, "Expected RuntimeError when marker exists without column"
            except RuntimeError as exc:
                assert "Inconsistent" in str(exc)
                assert PASSWORD_RESET_MIGRATION_ID in str(exc)
        finally:
            temp_engine.dispose()


def test_no_password_or_hash_leakage_in_responses_or_logs():
    """Responses and logs never contain plaintext passwords or password hashes."""
    login_rate_limiter.reset()
    register_rate_limiter.reset()
    secret_pw = "UltraSensitivePasswordValue!_1234567890"
    captured_logs: list[str] = []

    class CaptureHandler(logging.Handler):
        def emit(self, record):
            captured_logs.append(record.getMessage())

    handler = CaptureHandler()
    root_logger = logging.getLogger()
    root_logger.addHandler(handler)
    try:
        email, reg_data = _register_and_login(secret_pw, "noleak")
        assert secret_pw not in str(reg_data)
        assert "pbkdf2" not in str(reg_data).lower()
        assert "hashed_password" not in str(reg_data)

        login_bad = client.post("/api/v1/auth/login", json={"email": email, "password": secret_pw + "_bad"})
        assert secret_pw not in login_bad.text
        assert "pbkdf2" not in login_bad.text.lower()

        login_ok = client.post("/api/v1/auth/login", json={"email": email, "password": secret_pw})
        assert login_ok.status_code == 200
        assert secret_pw not in login_ok.text
        assert "hashed_password" not in login_ok.text

        combined_logs = "\n".join(captured_logs)
        assert secret_pw not in combined_logs
        assert "$pbkdf2-sha256$" not in combined_logs
    finally:
        root_logger.removeHandler(handler)


def test_google_auth_remains_functional_even_when_reset_flag_set():
    """Verified Google sign-in by google_sub is never blocked by password_reset_required."""
    login_rate_limiter.reset()
    original_client_id = settings.GOOGLE_CLIENT_ID
    settings.GOOGLE_CLIENT_ID = "test-wave2-client-id.apps.googleusercontent.com"
    sub = f"wave2-sub-{uuid.uuid4().hex[:8]}"
    email = f"guser_{uuid.uuid4().hex[:8]}@example.com"
    db = SessionLocal()
    try:
        g_user = User(
            full_name="Google Verified User",
            email=email,
            google_sub=sub,
            hashed_password=get_password_hash("random-unused-secret-value"),
            password_reset_required=True,
        )
        db.add(g_user)
        db.commit()

        claims = {
            "sub": sub,
            "email": email,
            "name": "Google Verified User",
            "iss": "https://accounts.google.com",
            "aud": settings.GOOGLE_CLIENT_ID,
            "exp": int(time.time()) + 3600,
            "email_verified": True,
        }
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=claims):
            resp = client.post("/api/v1/auth/google", json={"id_token": "mocked-valid-token"})
            assert resp.status_code == 200, resp.text
            assert resp.json()["user"]["email"] == email
            assert "password_reset_required" not in resp.json()["user"]
    finally:
        settings.GOOGLE_CLIENT_ID = original_client_id
        db.close()
        login_rate_limiter.reset()


def test_unknown_hash_format_rejected():
    """Unsupported/corrupt hash formats return (False, None) safely."""
    assert verify_and_update_password("Password123!", "plaintext-hash") == (False, None)
    assert verify_and_update_password("Password123!", "") == (False, None)


def test_password_reset_required_migration_requires_recovery_channel():
    """Refuses to flag existing users when recovery delivery is disabled or misconfigured."""
    disallowed_configs = (
        Settings(ENVIRONMENT="development", EMAIL_PROVIDER="disabled"),
        Settings(ENVIRONMENT="development", EMAIL_PROVIDER="console", DEV_LOG_RECOVERY_LINKS=False),
        Settings(ENVIRONMENT="production", EMAIL_PROVIDER="console", DEV_LOG_RECOVERY_LINKS=True),
        Settings(ENVIRONMENT="development", EMAIL_PROVIDER="smtp", SMTP_HOST="", EMAIL_FROM_ADDRESS="a@b.com"),
        Settings(ENVIRONMENT="development", EMAIL_PROVIDER="smtp", SMTP_HOST="localhost", EMAIL_FROM_ADDRESS=""),
        Settings(ENVIRONMENT="development", EMAIL_PROVIDER="resend", RESEND_API_KEY="", EMAIL_FROM_ADDRESS="a@b.com"),
    )
    for cfg in disallowed_configs:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "gated.db"
            temp_engine = create_engine(
                f"sqlite:///{db_path}",
                connect_args={"check_same_thread": False},
            )
            try:
                _create_legacy_users_table(
                    temp_engine,
                    [("Legacy", "leg@example.com", "$pbkdf2-sha256$29000$fake$h1")],
                )
                try:
                    ensure_users_password_reset_required_column(temp_engine, settings_obj=cfg)
                    assert False, f"Expected RuntimeError for provider={cfg.EMAIL_PROVIDER}"
                except RuntimeError as exc:
                    assert "FATAL" in str(exc)

                # Legacy DB must remain completely unmigrated and untouched
                with temp_engine.connect() as conn:
                    insp = inspect(conn)
                    assert "password_reset_required" not in {c["name"] for c in insp.get_columns("users")}
                    assert not insp.has_table(SCHEMA_MIGRATIONS_TABLE)
                    assert conn.exec_driver_sql("SELECT email FROM users").fetchall() == [("leg@example.com",)]
            finally:
                temp_engine.dispose()

    # Empty legacy DB (0 users) migrates cleanly even when EMAIL_PROVIDER=disabled
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "empty_legacy.db"
        temp_engine = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False},
        )
        try:
            _create_legacy_users_table(temp_engine, [])
            ensure_users_password_reset_required_column(
                temp_engine,
                settings_obj=Settings(ENVIRONMENT="development", EMAIL_PROVIDER="disabled"),
            )
            with temp_engine.connect() as conn:
                insp = inspect(conn)
                assert "password_reset_required" in {c["name"] for c in insp.get_columns("users")}
                markers = {
                    r[0]
                    for r in conn.exec_driver_sql(
                        f"SELECT id FROM {SCHEMA_MIGRATIONS_TABLE}"
                    ).fetchall()
                }
                assert markers == {PASSWORD_RESET_MIGRATION_ID, LEGACY_JWT_REVOCATION_MIGRATION_ID}
        finally:
            temp_engine.dispose()


def test_concurrent_hash_upgrade_does_not_overwrite_password_reset():
    """Login hash upgrade and non-upgrade paths never overwrite or bypass a concurrent reset."""
    from app.schemas.auth import UserLoginSchema
    from app.services.auth_service import auth_service

    old_pw = "LegacyBcryptOld!2026"
    new_pw = "FreshlyResetPassword!2026"
    old_bcrypt_hash = bcrypt_lib.hashpw(old_pw.encode("utf-8"), bcrypt_lib.gensalt(rounds=4)).decode("utf-8")
    new_pbkdf2_hash = get_password_hash(new_pw)

    db = SessionLocal()
    try:
        email = f"race_upg_{uuid.uuid4().hex[:8]}@example.com"
        user = User(
            full_name="Upgrade Race User",
            email=email,
            hashed_password=old_bcrypt_hash,
            password_reset_required=False,
        )
        db.add(user)
        db.commit()
        user_id = user.id

        # Simulate a password reset committing between verify_and_update_password() and UPDATE
        real_verify = verify_and_update_password

        def verify_then_concurrent_reset(plain: str, stored: str):
            res = real_verify(plain, stored)
            other_db = SessionLocal()
            try:
                other_db.query(User).filter(User.id == user_id).update(
                    {User.hashed_password: new_pbkdf2_hash, User.password_reset_required: False},
                    synchronize_session=False,
                )
                other_db.commit()
            finally:
                other_db.close()
            return res

        with patch(
            "app.services.auth_service.verify_and_update_password",
            side_effect=verify_then_concurrent_reset,
        ):
            authed, status_code = auth_service.authenticate_user_with_status(
                db, UserLoginSchema(email=email, password=old_pw)
            )
            assert authed is None
            assert status_code == "invalid_credentials"

        # Reset hash must remain intact and NOT be overwritten by stale upgrade hash
        db.expire_all()
        refreshed = db.query(User).filter(User.id == user_id).first()
        assert refreshed.hashed_password == new_pbkdf2_hash

        # Non-upgrade branch: concurrent flip of password_reset_required=True blocks stale login
        def verify_then_flag_reset(plain: str, stored: str):
            res = real_verify(plain, stored)
            other_db = SessionLocal()
            try:
                other_db.query(User).filter(User.id == user_id).update(
                    {User.password_reset_required: True},
                    synchronize_session=False,
                )
                other_db.commit()
            finally:
                other_db.close()
            return res

        with patch(
            "app.services.auth_service.verify_and_update_password",
            side_effect=verify_then_flag_reset,
        ):
            authed2, status_code2 = auth_service.authenticate_user_with_status(
                db, UserLoginSchema(email=email, password=new_pw)
            )
            assert authed2 is None
            assert status_code2 == "invalid_credentials"

        # Hash-upgrade commit followed by concurrent reset before refresh cannot leak new token_version
        bcrypt_pw = "RacePostCommit!2026"
        post_bcrypt_hash = bcrypt_lib.hashpw(
            bcrypt_pw.encode("utf-8"), bcrypt_lib.gensalt(rounds=4)
        ).decode("utf-8")
        email3 = f"race_post_{uuid.uuid4().hex[:8]}@example.com"
        user3 = User(
            full_name="Post Commit Race User",
            email=email3,
            hashed_password=post_bcrypt_hash,
            password_reset_required=False,
            token_version=0,
        )
        db.add(user3)
        db.commit()
        user3_id = user3.id

        real_refresh = db.refresh

        def refresh_after_concurrent_reset(instance, *args, **kwargs):
            other_db = SessionLocal()
            try:
                other_db.query(User).filter(User.id == user3_id).update(
                    {User.hashed_password: new_pbkdf2_hash, User.token_version: 1},
                    synchronize_session=False,
                )
                other_db.commit()
            finally:
                other_db.close()
            return real_refresh(instance, *args, **kwargs)

        with patch.object(db, "refresh", side_effect=refresh_after_concurrent_reset):
            authed3, status_code3 = auth_service.authenticate_user_with_status(
                db, UserLoginSchema(email=email3, password=bcrypt_pw)
            )
            assert authed3 is None
            assert status_code3 == "invalid_credentials"
    finally:
        db.close()


def test_legacy_jwt_revocation_migration_and_concurrency():
    """One-time migration revokes pre-upgrade ver=0 JWTs for flagged accounts only, idempotently."""
    from datetime import timedelta

    # 1. Fresh pre-Wave-2 DB (no password_reset_required, no token_version): atomic combined migration
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "combined_rev.db"
        eng = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        try:
            _create_legacy_users_table(
                eng, [("Old", "old@example.com", "$pbkdf2-sha256$600000$fake$old")]
            )
            ensure_users_password_reset_required_column(eng, settings_obj=DEV_OPT_IN_CONSOLE)
            ensure_legacy_jwt_revocation_migration(eng)
            ensure_legacy_jwt_revocation_migration(eng)
            with eng.begin() as conn:
                conn.exec_driver_sql(
                    "INSERT INTO users (full_name, email, hashed_password) VALUES "
                    "('New', 'new@example.com', '$pbkdf2-sha256$600000$fake$new')"
                )
            with eng.connect() as conn:
                rows = conn.exec_driver_sql(
                    "SELECT email, password_reset_required, token_version FROM users ORDER BY id"
                ).fetchall()
                assert rows == [
                    ("old@example.com", 1, 1),
                    ("new@example.com", 0, 0),
                ]
        finally:
            eng.dispose()

    # 2. Already-migrated DB (PASSWORD_RESET_MIGRATION_ID already recorded, token_version still 0)
    #    plus 4-thread concurrent initialization -> increments flagged rows ONCE only.
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "already_pw_mig.db"
        eng = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        try:
            with eng.begin() as conn:
                conn.exec_driver_sql(
                    "CREATE TABLE users ("
                    "id INTEGER PRIMARY KEY, full_name VARCHAR NOT NULL, email VARCHAR NOT NULL UNIQUE, "
                    "hashed_password VARCHAR NOT NULL, password_reset_required BOOLEAN NOT NULL DEFAULT 0, "
                    "token_version INTEGER NOT NULL DEFAULT 0)"
                )
                conn.exec_driver_sql(
                    f"CREATE TABLE {SCHEMA_MIGRATIONS_TABLE} ("
                    "id VARCHAR(128) PRIMARY KEY, applied_at VARCHAR(64) NOT NULL)"
                )
                conn.exec_driver_sql(
                    f"INSERT INTO {SCHEMA_MIGRATIONS_TABLE} (id, applied_at) VALUES (?, ?)",
                    (PASSWORD_RESET_MIGRATION_ID, "2026-12-23T00:00:00+00:00"),
                )
                conn.exec_driver_sql(
                    "INSERT INTO users (full_name, email, hashed_password, password_reset_required, token_version) VALUES "
                    "('Flagged', 'flagged@example.com', '$pbkdf2-sha256$600000$fake$f1', 1, 0),"
                    "('Fresh', 'fresh@example.com', '$pbkdf2-sha256$600000$fake$f2', 0, 0)"
                )

            barrier = threading.Barrier(4)
            errors: list[Exception] = []
            lock = threading.Lock()

            def runner():
                w_eng = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
                try:
                    barrier.wait()
                    ensure_legacy_jwt_revocation_migration(w_eng)
                except Exception as exc:
                    with lock:
                        errors.append(exc)
                finally:
                    w_eng.dispose()

            threads = [threading.Thread(target=runner) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert errors == [], f"Unexpected errors: {errors}"

            # Idempotent re-run must not increment again
            ensure_legacy_jwt_revocation_migration(eng)

            with eng.connect() as conn:
                rows = conn.exec_driver_sql(
                    "SELECT email, password_reset_required, token_version FROM users ORDER BY id"
                ).fetchall()
                assert rows == [
                    ("flagged@example.com", 1, 1),
                    ("fresh@example.com", 0, 0),
                ]
        finally:
            eng.dispose()

    # 3. End-to-end API proof: version-0 JWT fails after version bump, new JWT works
    db = SessionLocal()
    try:
        email = f"legacy_ver0_{uuid.uuid4().hex[:8]}@example.com"
        user = User(
            full_name="Ver0 User",
            email=email,
            hashed_password=get_password_hash("StrongLegacyPw!2026"),
            password_reset_required=False,
            token_version=0,
        )
        db.add(user)
        db.commit()
        uid = user.id

        old_v0_jwt = create_access_token(subject=uid, expires_delta=timedelta(minutes=5), token_version=0)
        assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {old_v0_jwt}"}).status_code == 200

        db.query(User).filter(User.id == uid).update({User.token_version: 1}, synchronize_session=False)
        db.commit()

        assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {old_v0_jwt}"}).status_code == 401
        new_v1_jwt = create_access_token(subject=uid, expires_delta=timedelta(minutes=5), token_version=1)
        assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {new_v1_jwt}"}).status_code == 200
    finally:
        db.close()


def test_pbkdf2_600k_rounds_upgrade_and_no_downgrade():
    """New hashes use 600,000 rounds; weaker hashes upgrade; stronger hashes are never downgraded."""
    from passlib.context import CryptContext

    assert PBKDF2_SHA256_ROUNDS == 600_000
    long_pw = ("S" * 72) + "_OWASP_600K_LONG_SUFFIX_2026!"
    new_h = get_password_hash(long_pw)
    assert new_h.startswith(f"$pbkdf2-sha256${PBKDF2_SHA256_ROUNDS}$")
    assert verify_and_update_password(long_pw, new_h) == (True, None)
    assert verify_and_update_password(("S" * 72) + "_WRONG_SUFFIX", new_h) == (False, None)

    weak_ctx = CryptContext(schemes=["pbkdf2_sha256"], pbkdf2_sha256__default_rounds=29000, deprecated="auto")
    weak_h = weak_ctx.hash(long_pw)
    ok_w, upg_w = verify_and_update_password(long_pw, weak_h)
    assert ok_w is True and upg_w is not None
    assert upg_w.startswith(f"$pbkdf2-sha256${PBKDF2_SHA256_ROUNDS}$")

    strong_ctx = CryptContext(schemes=["pbkdf2_sha256"], pbkdf2_sha256__default_rounds=700000, deprecated="auto")
    strong_h = strong_ctx.hash(long_pw)
    assert verify_and_update_password(long_pw, strong_h) == (True, None)


def test_case_insensitive_email_identity_and_concurrent_registration():
    """Consistent normalization, DB CI unique index with collision guard, and IntegrityError handling."""
    from sqlalchemy.exc import IntegrityError
    from app.schemas.auth import UserRegisterSchema
    from app.services.auth_service import auth_service

    login_rate_limiter.reset()
    register_rate_limiter.reset()
    unique_tag = uuid.uuid4().hex[:8]
    mixed_email = f"Alice.{unique_tag}@Example.COM"
    lower_email = mixed_email.lower()
    pw = "CaseInsensitivePw!2026"

    # 1. Mixed-case registration stores lowercase; login with another case works
    r_reg = client.post(
        "/api/v1/auth/register",
        json={"full_name": "Alice Case", "email": mixed_email, "password": pw},
    )
    assert r_reg.status_code == 201, r_reg.text
    assert r_reg.json()["user"]["email"] == lower_email

    r_login = client.post(
        "/api/v1/auth/login",
        json={"email": f"ALICE.{unique_tag.upper()}@example.com", "password": pw},
    )
    assert r_login.status_code == 200, r_login.text
    assert r_login.json()["user"]["email"] == lower_email

    # 2. Duplicate registration with different casing returns 400
    r_dup = client.post(
        "/api/v1/auth/register",
        json={"full_name": "Alice Dup", "email": f"aLiCe.{unique_tag}@example.com", "password": pw},
    )
    assert r_dup.status_code == 400

    # 3. Google login with mixed-case email matches existing lowercase account (blocks auto-link with 409)
    orig_client_id = settings.GOOGLE_CLIENT_ID
    settings.GOOGLE_CLIENT_ID = "ci-email-test-client.apps.googleusercontent.com"
    try:
        claims = {
            "sub": f"ci-sub-{unique_tag}",
            "email": f"ALICE.{unique_tag}@EXAMPLE.COM",
            "name": "Alice Google",
            "iss": "https://accounts.google.com",
            "aud": settings.GOOGLE_CLIENT_ID,
            "exp": int(time.time()) + 3600,
            "email_verified": True,
        }
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=claims):
            r_g = client.post("/api/v1/auth/google", json={"id_token": "mock-id-tok"})
            assert r_g.status_code == 409, r_g.text
    finally:
        settings.GOOGLE_CLIENT_ID = orig_client_id

    # 4. Concurrent duplicate registration with different casing -> 1 created, 1 conflict (no 500)
    race_tag = uuid.uuid4().hex[:8]
    results: list[tuple[bool, str | None]] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def reg_worker(addr: str):
        wdb = SessionLocal()
        try:
            barrier.wait()
            u, err = auth_service.register_user(
                wdb,
                UserRegisterSchema(full_name="Race User", email=addr, password=pw),
            )
            with lock:
                results.append((u is not None, err))
        finally:
            wdb.close()

    t1 = threading.Thread(target=reg_worker, args=(f"RaceUser.{race_tag}@Example.com",))
    t2 = threading.Thread(target=reg_worker, args=(f"raceuser.{race_tag}@example.com",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert sum(1 for ok, _ in results if ok) == 1
    assert sum(1 for ok, err in results if not ok and err == "User with this email already exists") == 1

    # 5. DB-level case-insensitive unique index & pre-flight collision guard
    with tempfile.TemporaryDirectory() as tmpdir:
        clean_eng = create_engine(f"sqlite:///{Path(tmpdir) / 'ci_clean.db'}", connect_args={"check_same_thread": False})
        try:
            _create_legacy_users_table(clean_eng, [("One", "one@example.com", "$pbkdf2-sha256$600000$fake$1")])
            ensure_users_email_ci_unique_index(clean_eng)
            ensure_users_email_ci_unique_index(clean_eng)  # idempotent
            try:
                with clean_eng.begin() as conn:
                    conn.exec_driver_sql(
                        "INSERT INTO users (full_name, email, hashed_password) VALUES "
                        "('Two', 'ONE@EXAMPLE.COM', '$pbkdf2-sha256$600000$fake$2')"
                    )
                assert False, "Expected IntegrityError from case-insensitive unique index"
            except IntegrityError:
                pass
        finally:
            clean_eng.dispose()

    with tempfile.TemporaryDirectory() as tmpdir:
        dup_eng = create_engine(f"sqlite:///{Path(tmpdir) / 'ci_dup.db'}", connect_args={"check_same_thread": False})
        try:
            _create_legacy_users_table(
                dup_eng,
                [
                    ("First", "dup@example.com", "$pbkdf2-sha256$600000$fake$1"),
                    ("Second", "DUP@example.com", "$pbkdf2-sha256$600000$fake$2"),
                ],
            )
            try:
                ensure_users_email_ci_unique_index(dup_eng)
                assert False, "Expected RuntimeError for pre-existing case-insensitive collision"
            except RuntimeError as exc:
                msg = str(exc)
                assert "1 case-insensitive duplicate" in msg
                assert "dup@example.com" not in msg.lower()
                assert EMAIL_CI_INDEX_NAME in msg
            with dup_eng.connect() as conn:
                # Both rows must remain intact (never silently merged or deleted)
                assert conn.exec_driver_sql("SELECT COUNT(*) FROM users").fetchone()[0] == 2
        finally:
            dup_eng.dispose()


if __name__ == "__main__":
    tests = [
        test_password_security_uses_isolated_database,
        test_90_char_password_exact_prefix_and_wrong_suffix,
        test_128_char_password_and_over_limit_validation,
        test_multibyte_utf8_passwords_over_72_bytes,
        test_existing_pbkdf2_account_login_and_no_downgrade,
        test_legacy_bcrypt_verify_reject_over_72_bytes_and_upgrade_to_pbkdf2,
        test_legacy_bcrypt_72_byte_suffix_not_silently_truncated,
        test_legacy_account_reset_required_blocks_login_without_user_enumeration,
        test_password_reset_required_migration_flags_existing_rows_only,
        test_password_reset_required_migration_fresh_empty_database,
        test_password_reset_required_migration_rolls_back_after_column_add_failure_and_retries,
        test_password_reset_required_migration_rolls_back_after_marker_insert_failure_and_retries,
        test_password_reset_required_migration_concurrent_init_consistent,
        test_password_reset_required_migration_ambiguous_state_fails_safely,
        test_password_reset_required_migration_requires_recovery_channel,
        test_concurrent_hash_upgrade_does_not_overwrite_password_reset,
        test_legacy_jwt_revocation_migration_and_concurrency,
        test_pbkdf2_600k_rounds_upgrade_and_no_downgrade,
        test_case_insensitive_email_identity_and_concurrent_registration,
        test_no_password_or_hash_leakage_in_responses_or_logs,
        test_google_auth_remains_functional_even_when_reset_flag_set,
        test_unknown_hash_format_rejected,
    ]
    for fn in tests:
        print(f"--- Running {fn.__name__} ---")
        fn()
        print(f"✓ {fn.__name__} PASSED")
    print(f"\nALL {len(tests)} WAVE 2 PASSWORD SECURITY TESTS PASSED!")
