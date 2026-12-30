"""Regression test suite for Google OAuth2 ID-token authentication (CWE-287).

All Google token verification calls are mocked; no network access is performed.
Runnable directly with Python or via pytest.
"""

import os
import sys
import tempfile
import time
import uuid
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from google.auth import exceptions as google_auth_exceptions
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.core.config import PROJECT_ROOT, Settings, settings
from app.core.security import get_password_hash, login_rate_limiter, verify_google_id_token
from app.db.models import User
from app.db.session import SessionLocal, engine, ensure_users_google_sub_column
from app.main import app

client = TestClient(app)

TEST_CLIENT_ID = "test-docmind-client-id.apps.googleusercontent.com"


def _make_claims(
    *,
    sub: str | None = None,
    email: str | None = None,
    name: str = "Verified Google User",
    iss: str = "https://accounts.google.com",
    aud: str = TEST_CLIENT_ID,
    exp: int | None = None,
    email_verified=True,
) -> dict:
    unique = uuid.uuid4().hex[:8]
    return {
        "sub": sub or f"google-sub-{unique}",
        "email": email or f"google_{unique}@example.com",
        "name": name,
        "iss": iss,
        "aud": aud,
        "exp": exp if exp is not None else int(time.time()) + 3600,
        "email_verified": email_verified,
    }


def _cleanup_user_by_email(email: str) -> None:
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.email == email.lower()).first()
        if user:
            db.delete(user)
            db.commit()
    finally:
        db.close()


def _cleanup_user_by_sub(google_sub: str) -> None:
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.google_sub == google_sub).first()
        if user:
            db.delete(user)
            db.commit()
    finally:
        db.close()


def test_missing_id_token_rejected():
    """Requests omitting id_token (including legacy email-only payload) return 422."""
    login_rate_limiter.reset()
    original_client_id = settings.GOOGLE_CLIENT_ID
    settings.GOOGLE_CLIENT_ID = TEST_CLIENT_ID
    try:
        for payload in (
            {"email": "victim@example.com", "name": "Attacker"},
            {"email": "victim@example.com"},
            {},
            {"id_token": ""},
            {"id_token": "   "},
        ):
            resp = client.post("/api/v1/auth/google", json=payload)
            assert resp.status_code == 422, f"Expected 422 for {payload}, got {resp.status_code}: {resp.text}"
    finally:
        settings.GOOGLE_CLIENT_ID = original_client_id
        login_rate_limiter.reset()


def test_missing_google_client_id_fails_closed():
    """Missing GOOGLE_CLIENT_ID must fail closed with HTTP 503."""
    login_rate_limiter.reset()
    original_client_id = settings.GOOGLE_CLIENT_ID
    settings.GOOGLE_CLIENT_ID = ""
    try:
        resp = client.post("/api/v1/auth/google", json={"id_token": "some-google-id-token"})
        assert resp.status_code == 503, f"Expected 503, got {resp.status_code}: {resp.text}"
        assert "GOOGLE_CLIENT_ID" in resp.json()["detail"]
        assert "some-google-id-token" not in resp.text

        # Direct helper guard
        try:
            verify_google_id_token("some-google-id-token", "")
            assert False, "Expected RuntimeError when client_id is empty"
        except RuntimeError as exc:
            assert "GOOGLE_CLIENT_ID" in str(exc)
    finally:
        settings.GOOGLE_CLIENT_ID = original_client_id
        login_rate_limiter.reset()


def test_invalid_token_returns_401_without_leaking_token():
    """Invalid signature/token raises ValueError -> HTTP 401 without echoing token."""
    login_rate_limiter.reset()
    original_client_id = settings.GOOGLE_CLIENT_ID
    settings.GOOGLE_CLIENT_ID = TEST_CLIENT_ID
    secret_like_token = "eyJhbGciOiJSUzI1NiJ9.fake-payload.secret-sig-value"
    try:
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            side_effect=ValueError(f"Token signature invalid for {secret_like_token}"),
        ):
            resp = client.post("/api/v1/auth/google", json={"id_token": secret_like_token})
            assert resp.status_code == 401, resp.text
            assert resp.headers.get("www-authenticate") == "Bearer"
            assert secret_like_token not in resp.text
            assert "secret-sig-value" not in resp.text
    finally:
        settings.GOOGLE_CLIENT_ID = original_client_id
        login_rate_limiter.reset()


def test_expired_token_returns_401():
    """Expired token (rejected by google-auth or exp defense-in-depth) returns HTTP 401."""
    login_rate_limiter.reset()
    original_client_id = settings.GOOGLE_CLIENT_ID
    settings.GOOGLE_CLIENT_ID = TEST_CLIENT_ID
    try:
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            side_effect=ValueError("Token expired"),
        ):
            resp = client.post("/api/v1/auth/google", json={"id_token": "expired-token"})
            assert resp.status_code == 401, resp.text

        # Defense-in-depth: expired exp claim even if verifier returned claims
        expired_claims = _make_claims(exp=int(time.time()) - 60)
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=expired_claims,
        ):
            resp = client.post("/api/v1/auth/google", json={"id_token": "expired-claim-token"})
            assert resp.status_code == 401, resp.text
    finally:
        settings.GOOGLE_CLIENT_ID = original_client_id
        login_rate_limiter.reset()


def test_incorrect_audience_returns_401():
    """Token minted for another audience returns HTTP 401."""
    login_rate_limiter.reset()
    original_client_id = settings.GOOGLE_CLIENT_ID
    settings.GOOGLE_CLIENT_ID = TEST_CLIENT_ID
    try:
        bad_aud_claims = _make_claims(aud="other-app.apps.googleusercontent.com")
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=bad_aud_claims,
        ):
            resp = client.post("/api/v1/auth/google", json={"id_token": "wrong-aud-token"})
            assert resp.status_code == 401, resp.text
    finally:
        settings.GOOGLE_CLIENT_ID = original_client_id
        login_rate_limiter.reset()


def test_incorrect_issuer_returns_401():
    """Token with non-Google issuer (GoogleAuthError or claim check) returns HTTP 401."""
    login_rate_limiter.reset()
    original_client_id = settings.GOOGLE_CLIENT_ID
    settings.GOOGLE_CLIENT_ID = TEST_CLIENT_ID
    try:
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            side_effect=google_auth_exceptions.GoogleAuthError("Wrong issuer"),
        ):
            resp = client.post("/api/v1/auth/google", json={"id_token": "wrong-iss-err-token"})
            assert resp.status_code == 401, resp.text

        bad_iss_claims = _make_claims(iss="https://evil.example.com")
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=bad_iss_claims,
        ):
            resp = client.post("/api/v1/auth/google", json={"id_token": "wrong-iss-claim-token"})
            assert resp.status_code == 401, resp.text
    finally:
        settings.GOOGLE_CLIENT_ID = original_client_id
        login_rate_limiter.reset()


def test_unverified_email_returns_401():
    """Token whose email_verified claim is not boolean True returns HTTP 401."""
    login_rate_limiter.reset()
    original_client_id = settings.GOOGLE_CLIENT_ID
    settings.GOOGLE_CLIENT_ID = TEST_CLIENT_ID
    try:
        for bad_verified in (False, None, "true", "false", 0, 1):
            claims = _make_claims(email_verified=bad_verified)
            with patch(
                "app.core.security.google_id_token.verify_oauth2_token",
                return_value=claims,
            ):
                resp = client.post("/api/v1/auth/google", json={"id_token": "unverified-token"})
                assert resp.status_code == 401, (
                    f"Expected 401 for email_verified={bad_verified!r}, got {resp.status_code}"
                )
    finally:
        settings.GOOGLE_CLIENT_ID = original_client_id
        login_rate_limiter.reset()


def test_valid_google_identity_and_stable_sub():
    """Valid ID token creates user by sub, returns working JWT, and reuses user by sub."""
    login_rate_limiter.reset()
    original_client_id = settings.GOOGLE_CLIENT_ID
    settings.GOOGLE_CLIENT_ID = TEST_CLIENT_ID
    sub = f"google-sub-{uuid.uuid4().hex[:10]}"
    initial_email = f"verified_{uuid.uuid4().hex[:8]}@example.com"
    updated_email = f"renamed_{uuid.uuid4().hex[:8]}@example.com"
    try:
        claims = _make_claims(sub=sub, email=initial_email.upper(), name="Dr. Verified User")
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=claims,
        ) as mock_verify:
            resp = client.post("/api/v1/auth/google", json={"id_token": "valid-google-token"})
            assert resp.status_code == 200, resp.text
            mock_verify.assert_called_once()
            assert mock_verify.call_args.kwargs.get("audience") == TEST_CLIENT_ID

        data = resp.json()
        assert data["token_type"] == "bearer"
        assert data["user"]["email"] == initial_email.lower()
        assert data["user"]["full_name"] == "Dr. Verified User"
        assert "google_sub" not in data["user"]
        user_id = data["user"]["id"]

        # Downstream JWT authentication works
        me_resp = client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {data['access_token']}"},
        )
        assert me_resp.status_code == 200, me_resp.text
        assert me_resp.json()["id"] == user_id

        # Second login with same sub but changed Google email resolves the SAME user
        claims_renamed = _make_claims(sub=sub, email=updated_email, name="Dr. Renamed User")
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=claims_renamed,
        ):
            resp2 = client.post("/api/v1/auth/google", json={"id_token": "valid-google-token-2"})
            assert resp2.status_code == 200, resp2.text
            assert resp2.json()["user"]["id"] == user_id
    finally:
        settings.GOOGLE_CLIENT_ID = original_client_id
        _cleanup_user_by_sub(sub)
        _cleanup_user_by_email(initial_email)
        _cleanup_user_by_email(updated_email)
        login_rate_limiter.reset()


def test_spoofed_request_body_email_rejected():
    """Extra email/name fields in the request body are rejected outright (HTTP 422)."""
    login_rate_limiter.reset()
    original_client_id = settings.GOOGLE_CLIENT_ID
    settings.GOOGLE_CLIENT_ID = TEST_CLIENT_ID
    victim_email = f"victim_{uuid.uuid4().hex[:8]}@example.com"
    try:
        claims = _make_claims(email=f"attacker_{uuid.uuid4().hex[:8]}@example.com")
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=claims,
        ):
            resp = client.post(
                "/api/v1/auth/google",
                json={"id_token": "valid-attacker-token", "email": victim_email},
            )
            assert resp.status_code == 422, f"Expected 422, got {resp.status_code}: {resp.text}"
            assert "access_token" not in resp.text

            resp_name = client.post(
                "/api/v1/auth/google",
                json={"id_token": "valid-attacker-token", "name": "Spoofed Name"},
            )
            assert resp_name.status_code == 422, resp_name.text
    finally:
        settings.GOOGLE_CLIENT_ID = original_client_id
        login_rate_limiter.reset()


def test_existing_local_account_not_auto_linked():
    """Google login must not silently link onto an existing password account with same email."""
    login_rate_limiter.reset()
    original_client_id = settings.GOOGLE_CLIENT_ID
    settings.GOOGLE_CLIENT_ID = TEST_CLIENT_ID
    existing_email = f"local_{uuid.uuid4().hex[:8]}@example.com"
    db = SessionLocal()
    try:
        local_user = User(
            full_name="Local User",
            email=existing_email,
            hashed_password=get_password_hash("StrongPassword123!"),
        )
        db.add(local_user)
        db.commit()
        db.refresh(local_user)

        claims = _make_claims(email=existing_email, name="Google Imposter")
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=claims,
        ):
            resp = client.post("/api/v1/auth/google", json={"id_token": "valid-token-same-email"})
            assert resp.status_code == 409, f"Expected 409, got {resp.status_code}: {resp.text}"

        db.refresh(local_user)
        assert local_user.google_sub is None
    finally:
        db.close()
        _cleanup_user_by_email(existing_email)
        settings.GOOGLE_CLIENT_ID = original_client_id
        login_rate_limiter.reset()


def test_transport_error_returns_503_without_leaking_token():
    """Network/cert-fetch failures return 503 and never leak the ID token."""
    login_rate_limiter.reset()
    original_client_id = settings.GOOGLE_CLIENT_ID
    settings.GOOGLE_CLIENT_ID = TEST_CLIENT_ID
    tok = "private-google-id-token-value"
    try:
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            side_effect=google_auth_exceptions.TransportError(f"Connection failed for {tok}"),
        ):
            resp = client.post("/api/v1/auth/google", json={"id_token": tok})
            assert resp.status_code == 503, resp.text
            assert tok not in resp.text
    finally:
        settings.GOOGLE_CLIENT_ID = original_client_id
        login_rate_limiter.reset()


def test_google_login_rate_limiting():
    """Repeated Google login attempts trigger HTTP 429 with Retry-After header.

    Uses plain TestClient(app) without the Starlette >= 0.44.0 `client` kwarg so this
    test remains compatible with all FastAPI/Starlette versions allowed by requirements.txt.
    """
    login_rate_limiter.reset()
    original_client_id = settings.GOOGLE_CLIENT_ID
    original_trust_proxy = settings.TRUST_PROXY_HEADERS
    settings.GOOGLE_CLIENT_ID = TEST_CLIENT_ID
    settings.TRUST_PROXY_HEADERS = False
    try:
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            side_effect=ValueError("Invalid token"),
        ):
            for i in range(10):
                resp = client.post("/api/v1/auth/google", json={"id_token": f"bad-token-{i}"})
                assert resp.status_code == 401, f"Expected 401 on attempt {i + 1}, got {resp.status_code}"

            resp_429 = client.post("/api/v1/auth/google", json={"id_token": "bad-token-11"})
            assert resp_429.status_code == 429, f"Expected 429 on 11th attempt, got {resp_429.status_code}"
            assert "Retry-After" in resp_429.headers
    finally:
        settings.GOOGLE_CLIENT_ID = original_client_id
        settings.TRUST_PROXY_HEADERS = original_trust_proxy
        login_rate_limiter.reset()


def test_google_sub_migration_idempotent_and_unique():
    """Verify users.google_sub migration preserves rows, is idempotent, and enforces uniqueness."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "legacy.db"
        temp_engine = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False},
        )
        try:
            # Simulate legacy users table without google_sub column
            with temp_engine.begin() as conn:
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
                conn.exec_driver_sql(
                    "INSERT INTO users (full_name, email, hashed_password) VALUES "
                    "('Alice Legacy', 'alice@example.com', 'hash-a'),"
                    "('Bob Legacy', 'bob@example.com', 'hash-b')"
                )

            # First migration adds column + unique index and preserves existing rows
            ensure_users_google_sub_column(temp_engine)
            # Second migration is a safe no-op (idempotent)
            ensure_users_google_sub_column(temp_engine)

            with temp_engine.connect() as conn:
                inspector = inspect(conn)
                cols = {c["name"] for c in inspector.get_columns("users")}
                assert "google_sub" in cols

                indexes = {idx["name"]: idx for idx in inspector.get_indexes("users")}
                assert "ix_users_google_sub" in indexes
                assert indexes["ix_users_google_sub"]["unique"]

                rows = conn.exec_driver_sql(
                    "SELECT email, google_sub FROM users ORDER BY email"
                ).fetchall()
                assert rows == [("alice@example.com", None), ("bob@example.com", None)]

            # Multiple NULL google_sub values remain allowed; duplicate non-null fails
            with temp_engine.begin() as conn:
                conn.exec_driver_sql(
                    "INSERT INTO users (full_name, email, hashed_password, google_sub) "
                    "VALUES ('G1', 'g1@example.com', 'hash-1', 'sub-unique-1')"
                )
            try:
                with temp_engine.begin() as conn:
                    conn.exec_driver_sql(
                        "INSERT INTO users (full_name, email, hashed_password, google_sub) "
                        "VALUES ('G2', 'g2@example.com', 'hash-2', 'sub-unique-1')"
                    )
                assert False, "Expected IntegrityError for duplicate google_sub"
            except IntegrityError:
                pass

            # Column present without index -> migration adds missing unique index
            db_path2 = Path(tmpdir) / "partial.db"
            partial_engine = create_engine(
                f"sqlite:///{db_path2}",
                connect_args={"check_same_thread": False},
            )
            try:
                with partial_engine.begin() as conn:
                    conn.exec_driver_sql(
                        """
                        CREATE TABLE users (
                            id INTEGER PRIMARY KEY,
                            full_name VARCHAR NOT NULL,
                            email VARCHAR NOT NULL UNIQUE,
                            hashed_password VARCHAR NOT NULL,
                            google_sub VARCHAR
                        )
                        """
                    )
                ensure_users_google_sub_column(partial_engine)
                with partial_engine.connect() as conn:
                    indexes = {idx["name"]: idx for idx in inspect(conn).get_indexes("users")}
                    assert "ix_users_google_sub" in indexes
                    assert indexes["ix_users_google_sub"]["unique"]
            finally:
                partial_engine.dispose()

            # Partial alternative unique index does not satisfy full uniqueness -> full index created
            db_path3 = Path(tmpdir) / "partial_alt_idx.db"
            alt_idx_engine = create_engine(
                f"sqlite:///{db_path3}",
                connect_args={"check_same_thread": False},
            )
            try:
                with alt_idx_engine.begin() as conn:
                    conn.exec_driver_sql(
                        """
                        CREATE TABLE users (
                            id INTEGER PRIMARY KEY,
                            full_name VARCHAR NOT NULL,
                            email VARCHAR NOT NULL UNIQUE,
                            hashed_password VARCHAR NOT NULL,
                            google_sub VARCHAR
                        )
                        """
                    )
                    conn.exec_driver_sql(
                        "CREATE UNIQUE INDEX custom_partial_sub ON users (google_sub) WHERE id < 100"
                    )
                ensure_users_google_sub_column(alt_idx_engine)
                with alt_idx_engine.connect() as conn:
                    indexes = {idx["name"]: idx for idx in inspect(conn).get_indexes("users")}
                    assert "ix_users_google_sub" in indexes
                    assert indexes["ix_users_google_sub"]["unique"]
            finally:
                alt_idx_engine.dispose()

            # Partial index named ix_users_google_sub raises RuntimeError instead of dropping it
            db_path4 = Path(tmpdir) / "partial_named_idx.db"
            named_idx_engine = create_engine(
                f"sqlite:///{db_path4}",
                connect_args={"check_same_thread": False},
            )
            try:
                with named_idx_engine.begin() as conn:
                    conn.exec_driver_sql(
                        """
                        CREATE TABLE users (
                            id INTEGER PRIMARY KEY,
                            full_name VARCHAR NOT NULL,
                            email VARCHAR NOT NULL UNIQUE,
                            hashed_password VARCHAR NOT NULL,
                            google_sub VARCHAR
                        )
                        """
                    )
                    conn.exec_driver_sql(
                        "CREATE UNIQUE INDEX ix_users_google_sub ON users (google_sub) WHERE id < 100"
                    )
                try:
                    ensure_users_google_sub_column(named_idx_engine)
                    assert False, "Expected RuntimeError for partial ix_users_google_sub"
                except RuntimeError as exc:
                    assert "does not enforce full uniqueness" in str(exc)
            finally:
                named_idx_engine.dispose()
        finally:
            temp_engine.dispose()


def test_google_client_id_ignores_empty_compose_env():
    """Empty GOOGLE_CLIENT_ID env var from Compose interpolation preserves .env value."""
    with tempfile.TemporaryDirectory() as tmpdir:
        env_file = Path(tmpdir) / ".env"
        env_file.write_text("GOOGLE_CLIENT_ID=dotenv-client-id.apps.googleusercontent.com\n")
        original = os.environ.get("GOOGLE_CLIENT_ID")
        os.environ["GOOGLE_CLIENT_ID"] = ""
        try:
            loaded = Settings(_env_file=str(env_file))
            assert loaded.GOOGLE_CLIENT_ID == "dotenv-client-id.apps.googleusercontent.com"

            os.environ["GOOGLE_CLIENT_ID"] = "host-client-id.apps.googleusercontent.com"
            override = Settings(_env_file=str(env_file))
            assert override.GOOGLE_CLIENT_ID == "host-client-id.apps.googleusercontent.com"
        finally:
            if original is None:
                os.environ.pop("GOOGLE_CLIENT_ID", None)
            else:
                os.environ["GOOGLE_CLIENT_ID"] = original


def test_google_auth_uses_isolated_database():
    """Verify Google auth suite and startup migrations ran against an isolated temp DB."""
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    prod_db = (PROJECT_ROOT / "data" / "docmind.db").resolve()
    configured_db = Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve()
    assert configured_db == isolated_db.resolve()
    assert configured_db != prod_db

    with engine.connect() as conn:
        from sqlalchemy import inspect as sa_inspect
        cols = {c["name"] for c in sa_inspect(conn).get_columns("users")}
        assert "google_sub" in cols


if __name__ == "__main__":
    tests = [
        test_google_auth_uses_isolated_database,
        test_missing_id_token_rejected,
        test_missing_google_client_id_fails_closed,
        test_invalid_token_returns_401_without_leaking_token,
        test_expired_token_returns_401,
        test_incorrect_audience_returns_401,
        test_incorrect_issuer_returns_401,
        test_unverified_email_returns_401,
        test_valid_google_identity_and_stable_sub,
        test_spoofed_request_body_email_rejected,
        test_existing_local_account_not_auto_linked,
        test_transport_error_returns_503_without_leaking_token,
        test_google_login_rate_limiting,
        test_google_sub_migration_idempotent_and_unique,
        test_google_client_id_ignores_empty_compose_env,
    ]
    for fn in tests:
        print(f"--- Running {fn.__name__} ---")
        fn()
        print(f"✓ {fn.__name__} PASSED")
    print(f"\nALL {len(tests)} GOOGLE AUTH REGRESSION TESTS PASSED!")
