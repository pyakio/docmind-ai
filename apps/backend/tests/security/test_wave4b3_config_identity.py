"""Regression tests for Wave 4B-3 Configuration & Identity Normalization Hardening.

Covers:
1. CI SECRET_KEY configuration (ephemeral masked runtime generation, fail-fast without key).
2. FRONTEND_BASE_URL structural validation across development, staging, and production.
3. Email normalization (LOWER(TRIM(email))) across registration, password login,
   Google authentication, account recovery, and database unique index alignment/upgrade.
"""

import os
import secrets
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.core.config import (
    PROJECT_ROOT,
    Settings,
    settings,
    validate_email_configuration,
    validate_frontend_base_url,
)
from app.core.security import get_password_hash
from app.db.models import User
from app.db.session import (
    EMAIL_CI_INDEX_NAME,
    SessionLocal,
    ensure_users_email_ci_unique_index,
)
from app.main import app
from app.services.recovery_service import build_recovery_url

client = TestClient(app)


def test_wave4b3_uses_isolated_database():
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    prod_db = (PROJECT_ROOT / "data" / "docmind.db").resolve()
    configured_db = Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve()
    assert configured_db == isolated_db.resolve()
    assert configured_db != prod_db


def test_ci_workflow_secret_key_ephemeral_and_fail_fast():
    ci_path = PROJECT_ROOT / ".github" / "workflows" / "ci.yml"
    data = yaml.safe_load(ci_path.read_text(encoding="utf-8"))
    steps = data["jobs"]["backend-checks"]["steps"]
    step_names = [s.get("name", "") for s in steps]
    gen_idx = next(i for i, n in enumerate(step_names) if "SECRET_KEY" in n)
    test_idx = next(i for i, n in enumerate(step_names) if "Run Backend Tests" in n)
    assert gen_idx < test_idx

    gen_run = steps[gen_idx]["run"]
    assert "secrets.token_urlsafe" in gen_run
    assert "::add-mask::" in gen_run
    assert "GITHUB_ENV" in gen_run

    # Verify backend import WITHOUT SECRET_KEY fails fast
    with tempfile.TemporaryDirectory() as tmpdir:
        base_env = os.environ.copy()
        base_env.pop("SECRET_KEY", None)
        base_env["ENVIRONMENT"] = "development"
        base_env["DATABASE_URL"] = f"sqlite:///{Path(tmpdir) / 'no_key.db'}"
        base_env["CHROMADB_DIR"] = str(Path(tmpdir) / "chroma")
        base_env["UPLOAD_DIR"] = str(Path(tmpdir) / "uploads")
        base_env["OPENAI_API_KEY"] = ""
        base_env["GEMINI_API_KEY"] = ""

        # Disable dotenv loading in the no-key probe so a developer's local .env cannot mask missing SECRET_KEY
        no_key_code = (
            f"import sys\n"
            f"sys.path.insert(0, {str(BACKEND_DIR)!r})\n"
            "from app.core import config as cfg\n"
            "from pydantic_settings import SettingsConfigDict\n"
            "class NoEnvSettings(cfg.Settings):\n"
            "    model_config = SettingsConfigDict(env_file=None, extra='ignore')\n"
            "cfg.validate_secret_key_configuration(NoEnvSettings())\n"
        )
        fail_res = subprocess.run(
            [sys.executable, "-c", no_key_code],
            env=base_env,
            cwd=tmpdir,
            capture_output=True,
            text=True,
            check=False,
        )
        assert fail_res.returncode != 0
        assert "FATAL" in (fail_res.stderr + fail_res.stdout)

        # Verify backend import WITH ephemeral runtime-generated test-only SECRET_KEY succeeds
        ok_env = base_env.copy()
        ok_env["SECRET_KEY"] = secrets.token_urlsafe(48)
        ok_env["DATABASE_URL"] = f"sqlite:///{Path(tmpdir) / 'with_key.db'}"
        ok_res = subprocess.run(
            [sys.executable, "-c", f"import sys; sys.path.insert(0, {str(BACKEND_DIR)!r}); import app.main"],
            env=ok_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert ok_res.returncode == 0, ok_res.stderr


def test_frontend_base_url_validation_all_environments():
    # Valid local dev URLs
    for dev_url in (
        "http://localhost:5173",
        "http://localhost:3000",
        "http://127.0.0.1:5173",
        "http://[::1]:5173",
        "https://app.example.com",
        "https://app.example.com:8443",
        "https://app.example.com/docmind",
    ):
        validate_frontend_base_url(Settings(ENVIRONMENT="development", FRONTEND_BASE_URL=dev_url))

    # Valid non-local HTTPS URLs
    for env_name in ("staging", "production"):
        for https_url in (
            "https://app.docmind.ai",
            "https://staging.docmind.ai:8443",
            "https://app.docmind.ai/",
        ):
            validate_frontend_base_url(Settings(ENVIRONMENT=env_name, FRONTEND_BASE_URL=https_url))

        # Non-local rejects HTTP
        for insecure_url in ("http://localhost:3000", "http://staging.docmind.ai"):
            try:
                validate_email_configuration(
                    Settings(
                        ENVIRONMENT=env_name,
                        EMAIL_PROVIDER="resend",
                        EMAIL_FROM_ADDRESS="noreply@docmind.ai",
                        RESEND_API_KEY="dummy-key",
                        FRONTEND_BASE_URL=insecure_url,
                    )
                )
                raise AssertionError(f"Expected RuntimeError for {env_name} + {insecure_url}")
            except RuntimeError as err:
                assert "https://" in str(err)

    # Structurally invalid URLs rejected across every environment (no credential echo)
    cred_secret = "never-echo-this-cred"
    bad_urls = (
        "",
        "   ",
        "https://",
        "https://:443",
        "https://app.example.com:abc",
        "https://app.example.com:0",
        "https://app.example.com:99999",
        f"https://user:{cred_secret}@app.example.com",
        "https://app.example.com?next=evil",
        "https://app.example.com#frag",
        "https://app.example.com\\evil",
        "https://app.example.com\nevil",
        "https://.bad.example.com",
        "https://bad..example.com",
        "https://app.example%2Flogin",
        "https://app.example%40evil.com",
        "ftp://example.com",
        "javascript:alert(1)",
    )
    for env_name in ("development", "staging", "production"):
        for bad_url in bad_urls:
            try:
                validate_frontend_base_url(Settings(ENVIRONMENT=env_name, FRONTEND_BASE_URL=bad_url))
                raise AssertionError(f"Expected RuntimeError for {env_name} + {bad_url!r}")
            except RuntimeError as err:
                assert "FATAL" in str(err)
                assert cred_secret not in str(err)

    # Recovery URL generation continues working cleanly
    orig_url = settings.FRONTEND_BASE_URL
    try:
        settings.FRONTEND_BASE_URL = "https://app.docmind.ai/"
        assert build_recovery_url("tok123") == "https://app.docmind.ai/reset-password#token=tok123"
    finally:
        settings.FRONTEND_BASE_URL = orig_url


def test_email_normalization_end_to_end_flows():
    db = SessionLocal()
    orig_client_id = settings.GOOGLE_CLIENT_ID
    orig_cooldown = settings.RECOVERY_EMAIL_COOLDOWN_SECONDS
    try:
        settings.GOOGLE_CLIENT_ID = "test-client-id.apps.googleusercontent.com"
        settings.RECOVERY_EMAIL_COOLDOWN_SECONDS = 0

        tag = uuid.uuid4().hex[:8]
        pw = "NormalizedStrong!2026"
        canonical_email = f"legacy.{tag}@example.com"
        raw_legacy_email = f"  Legacy.{tag}@Example.COM  "

        # Seed a legacy row with mixed case + surrounding whitespace
        legacy_user = User(
            full_name="Legacy Whitespace",
            email=raw_legacy_email,
            hashed_password=get_password_hash(pw),
            is_active=True,
            password_reset_required=False,
        )
        db.add(legacy_user)
        db.commit()
        db.refresh(legacy_user)
        legacy_id = legacy_user.id

        # Duplicate registration with normalized or variant email is blocked
        for dup in (canonical_email, f"LEGACY.{tag}@EXAMPLE.COM", f" {canonical_email} "):
            r_dup = client.post(
                "/api/v1/auth/register",
                json={"full_name": "Dup", "email": dup, "password": pw},
            )
            assert r_dup.status_code in (400, 422), r_dup.text

        # Password login works with canonical and uppercase/whitespace email
        for variant in (canonical_email, f"  LEGACY.{tag}@Example.com  "):
            r_login = client.post("/api/v1/auth/login", json={"email": variant, "password": pw})
            assert r_login.status_code == 200, r_login.text
            assert r_login.json()["user"]["id"] == legacy_id

        # Google authentication detects existing local account (no auto-link)
        with patch(
            "app.api.v1.endpoints.auth.verify_google_id_token",
            return_value={
                "sub": f"gsub-{tag}",
                "email": canonical_email,
                "name": "Google Attempt",
            },
        ):
            r_g = client.post("/api/v1/auth/google", json={"id_token": "tok"})
            assert r_g.status_code == 409, r_g.text

        # Recovery locates the legacy row using LOWER(TRIM(email))
        sent_urls: list[str] = []
        with patch(
            "app.services.recovery_service.email_service.send_recovery_email",
            side_effect=lambda _to, url: sent_urls.append(url),
        ):
            r_fp = client.post(
                "/api/v1/auth/forgot-password",
                json={"email": f"  LEGACY.{tag}@example.com  "},
            )
            assert r_fp.status_code == 200
        assert len(sent_urls) == 1
        raw_tok = sent_urls[0].split("#token=", 1)[1]
        r_reset = client.post(
            "/api/v1/auth/reset-password",
            json={"token": raw_tok, "new_password": "UpdatedStrongPassword!2026"},
        )
        assert r_reset.status_code == 200, r_reset.text
    finally:
        settings.GOOGLE_CLIENT_ID = orig_client_id
        settings.RECOVERY_EMAIL_COOLDOWN_SECONDS = orig_cooldown
        db.close()


def test_email_ci_trim_index_upgrade_and_collision_guard():
    # Verify index matcher accepts PostgreSQL-rendered cast form and rejects composite/partial indexes
    from app.db.session import _index_covers_lower_trim_email

    assert _index_covers_lower_trim_email(
        "CREATE UNIQUE INDEX ux_users_email_lower ON public.users USING btree (lower(btrim((email)::text)))"
    )
    assert _index_covers_lower_trim_email(
        "CREATE UNIQUE INDEX ux_users_email_lower ON users (LOWER(TRIM(email)))"
    )
    assert not _index_covers_lower_trim_email(
        "CREATE UNIQUE INDEX ux_users_email_lower ON users (LOWER(TRIM(email)), id)"
    )
    assert not _index_covers_lower_trim_email(
        "CREATE UNIQUE INDEX ux_users_email_lower ON users (LOWER(TRIM(email))) WHERE is_active = 1"
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        # 1. Upgrading a legacy LOWER(email) index to LOWER(TRIM(email)) preserves rows and blocks whitespace dupes
        ok_db = Path(tmpdir) / "upgrade_idx.db"
        ok_engine = create_engine(f"sqlite:///{ok_db}", connect_args={"check_same_thread": False})
        try:
            with ok_engine.begin() as conn:
                conn.exec_driver_sql(
                    "CREATE TABLE users (id INTEGER PRIMARY KEY, email VARCHAR NOT NULL UNIQUE, "
                    "hashed_password VARCHAR NOT NULL)"
                )
                conn.exec_driver_sql(
                    f"CREATE UNIQUE INDEX {EMAIL_CI_INDEX_NAME} ON users (LOWER(email))"
                )
                conn.exec_driver_sql(
                    "INSERT INTO users (email, hashed_password) VALUES ('alice@example.com', 'h1')"
                )

            ensure_users_email_ci_unique_index(ok_engine)
            ensure_users_email_ci_unique_index(ok_engine)  # idempotent

            with ok_engine.connect() as conn:
                idx_sql = conn.exec_driver_sql(
                    "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
                    (EMAIL_CI_INDEX_NAME,),
                ).fetchone()[0]
                assert "lower(trim(email))" in idx_sql.lower().replace(" ", "")
                assert conn.execute(text("SELECT COUNT(*) FROM users")).scalar() == 1

            # Direct DB insert of whitespace/case duplicate must fail with IntegrityError
            try:
                with ok_engine.begin() as conn:
                    conn.exec_driver_sql(
                        "INSERT INTO users (email, hashed_password) VALUES ('  ALICE@example.com  ', 'h2')"
                    )
                raise AssertionError("Expected IntegrityError for LOWER(TRIM(email)) duplicate")
            except IntegrityError:
                pass
        finally:
            ok_engine.dispose()

        # 2. Conflicting existing rows fail safely without merging or deleting
        bad_db = Path(tmpdir) / "conflict_idx.db"
        bad_engine = create_engine(f"sqlite:///{bad_db}", connect_args={"check_same_thread": False})
        try:
            with bad_engine.begin() as conn:
                conn.exec_driver_sql(
                    "CREATE TABLE users (id INTEGER PRIMARY KEY, email VARCHAR NOT NULL UNIQUE, "
                    "hashed_password VARCHAR NOT NULL)"
                )
                conn.exec_driver_sql(
                    "INSERT INTO users (email, hashed_password) VALUES "
                    "('bob@example.com', 'h1'), ('  BOB@example.com  ', 'h2')"
                )

            try:
                ensure_users_email_ci_unique_index(bad_engine)
                raise AssertionError("Expected RuntimeError for conflicting LOWER(TRIM(email)) rows")
            except RuntimeError as err:
                assert EMAIL_CI_INDEX_NAME in str(err)
                assert "bob@example.com" not in str(err).lower()

            with bad_engine.connect() as conn:
                assert conn.execute(text("SELECT COUNT(*) FROM users")).scalar() == 2
        finally:
            bad_engine.dispose()


if __name__ == "__main__":
    tests = [
        test_wave4b3_uses_isolated_database,
        test_ci_workflow_secret_key_ephemeral_and_fail_fast,
        test_frontend_base_url_validation_all_environments,
        test_email_normalization_end_to_end_flows,
        test_email_ci_trim_index_upgrade_and_collision_guard,
    ]
    for fn in tests:
        print(f"--- Running {fn.__name__} ---")
        fn()
        print(f"✓ {fn.__name__} PASSED")
    print(f"\nALL {len(tests)} WAVE 4B-3 CONFIG & IDENTITY TESTS PASSED!")
