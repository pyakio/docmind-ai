"""Regression tests for email-verified password reset and legacy Google account recovery.

Mocks SMTP, Resend, and Google token verification; runs exclusively on the isolated temp DB.
Never logs, prints, or exposes passwords, hashes, credentials, or raw recovery tokens.
"""

import logging
import sys
import tempfile
import threading
import time
import uuid
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.core.config import PROJECT_ROOT, Settings, settings, validate_email_configuration
from app.core.security import (
    forgot_password_rate_limiter,
    get_password_hash,
    login_rate_limiter,
    recovery_confirm_rate_limiter,
)
from app.db.models import PasswordResetToken, User
from app.db.session import (
    SCHEMA_MIGRATIONS_TABLE,
    SessionLocal,
    ensure_password_reset_tokens_table,
    ensure_users_password_reset_required_column,
    ensure_users_token_version_column,
)
from app.main import app, run_startup_checks_and_init
from app.services.email_service import EmailDeliveryError, email_service
from app.services.recovery_service import (
    _utc_now_naive,
    hash_recovery_token,
    recovery_service,
)

client = TestClient(app)
TEST_CLIENT_ID = "recovery-test-client-id.apps.googleusercontent.com"


def _create_user(db, *, prefix: str, reset_required: bool = True, google_sub: str | None = None, pw: str = "OldShortPass!"):
    email = f"{prefix}_{uuid.uuid4().hex[:8]}@example.com"
    user = User(
        full_name=f"Recovery {prefix}",
        email=email,
        google_sub=google_sub,
        hashed_password=get_password_hash(pw),
        password_reset_required=reset_required,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user, email


def _extract_token(reset_url: str) -> str:
    assert "/reset-password#token=" in reset_url
    return reset_url.split("#token=", 1)[1]


def _make_google_claims(email: str, sub: str, *, email_verified: bool = True) -> dict:
    return {
        "sub": sub,
        "email": email,
        "name": "Verified Recovery User",
        "iss": "https://accounts.google.com",
        "aud": TEST_CLIENT_ID,
        "exp": int(time.time()) + 3600,
        "email_verified": email_verified,
    }


def _reset_limiters():
    login_rate_limiter.reset()
    forgot_password_rate_limiter.reset()
    recovery_confirm_rate_limiter.reset()


def test_account_recovery_uses_isolated_database():
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    assert Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve() == isolated_db.resolve()
    assert Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve() != (PROJECT_ROOT / "data" / "docmind.db").resolve()


def test_valid_password_recovery_clears_reset_flag_and_stores_hashed_token():
    """Valid flow stores only token hash, uses fragment URL, updates full PBKDF2 pw, clears flag, no JWT."""
    _reset_limiters()
    db = SessionLocal()
    try:
        user, email = _create_user(db, prefix="valid_pw", reset_required=True)
        user_id = user.id

        # Login blocked before reset
        pre = client.post("/api/v1/auth/login", json={"email": email, "password": "OldShortPass!"})
        assert pre.status_code == 403

        sent: dict = {}

        def capture_email(to_email: str, reset_url: str, **_kwargs):
            sent["to"] = to_email
            sent["url"] = reset_url

        with patch("app.services.recovery_service.email_service.send_recovery_email", side_effect=capture_email):
            r_forgot = client.post("/api/v1/auth/forgot-password", json={"email": email})
            assert r_forgot.status_code == 200, r_forgot.text
            assert email not in r_forgot.text

        raw_token = _extract_token(sent["url"])
        assert sent["to"] == email

        # Verify raw token is NOT stored in DB (SHA-256 hash only)
        db.expire_all()
        rows = db.query(PasswordResetToken).filter(PasswordResetToken.user_id == user_id).all()
        assert len(rows) == 1
        assert rows[0].token_hash != raw_token
        assert rows[0].token_hash == hash_recovery_token(raw_token)
        assert rows[0].used_at is None

        # Reset with a 95-character password (proves full-length PBKDF2 hashing)
        new_pw = ("N" * 72) + "NEW_LONG_SUFFIX_95_CHARS!"
        r_reset = client.post(
            "/api/v1/auth/reset-password",
            json={"token": raw_token, "new_password": new_pw},
        )
        assert r_reset.status_code == 200, r_reset.text
        assert "access_token" not in r_reset.text  # Never auto-issues JWT

        db.expire_all()
        refreshed = db.query(User).filter(User.id == user_id).first()
        assert refreshed.password_reset_required is False
        assert refreshed.hashed_password.startswith("$pbkdf2-sha256$")

        # Full password works; 72-char prefix rejected
        assert client.post("/api/v1/auth/login", json={"email": email, "password": new_pw}).status_code == 200
        assert client.post("/api/v1/auth/login", json={"email": email, "password": "N" * 72}).status_code == 401

        # Reused token rejected
        r_reuse = client.post(
            "/api/v1/auth/reset-password",
            json={"token": raw_token, "new_password": "AnotherValidPassword123!"},
        )
        assert r_reuse.status_code == 400
    finally:
        db.close()


def test_expired_invalid_and_superseded_tokens():
    """Expired, random invalid, and superseded tokens are all rejected with 400."""
    _reset_limiters()
    db = SessionLocal()
    try:
        user, email = _create_user(db, prefix="tok_states", reset_required=True)
        user_id = user.id
        sent_urls: list[str] = []

        orig_cooldown = settings.RECOVERY_EMAIL_COOLDOWN_SECONDS
        settings.RECOVERY_EMAIL_COOLDOWN_SECONDS = 0
        try:
            with patch(
                "app.services.recovery_service.email_service.send_recovery_email",
                side_effect=lambda _to, url, **_kw: sent_urls.append(url),
            ):
                assert client.post("/api/v1/auth/forgot-password", json={"email": email}).status_code == 200
                tok1 = _extract_token(sent_urls[-1])
                assert client.post("/api/v1/auth/forgot-password", json={"email": email}).status_code == 200
                tok2 = _extract_token(sent_urls[-1])
        finally:
            settings.RECOVERY_EMAIL_COOLDOWN_SECONDS = orig_cooldown

        # Superseded tok1 rejected
        assert client.post(
            "/api/v1/auth/reset-password",
            json={"token": tok1, "new_password": "ValidPassword123!"},
        ).status_code == 400

        # Random invalid token rejected
        assert client.post(
            "/api/v1/auth/reset-password",
            json={"token": "invalid-token-" + uuid.uuid4().hex, "new_password": "ValidPassword123!"},
        ).status_code == 400

        # Expire tok2 -> rejected
        db.query(PasswordResetToken).filter(
            PasswordResetToken.token_hash == hash_recovery_token(tok2)
        ).update({PasswordResetToken.expires_at: _utc_now_naive() - timedelta(minutes=1)})
        db.commit()

        assert client.post(
            "/api/v1/auth/reset-password",
            json={"token": tok2, "new_password": "ValidPassword123!"},
        ).status_code == 400

        db.expire_all()
        assert db.query(User).filter(User.id == user_id).first().password_reset_required is True
    finally:
        db.close()


def test_email_enumeration_prevention_rate_limits_and_delivery_failure():
    """Uniform 200 responses across nonexistent, cooldown, hourly cap, and delivery errors; IP 429."""
    _reset_limiters()
    db = SessionLocal()
    try:
        user, email = _create_user(db, prefix="enum_rl", reset_required=True)
        user_id = user.id
        missing_email = f"nobody_{uuid.uuid4().hex[:8]}@example.com"
        calls: list[str] = []

        with patch(
            "app.services.recovery_service.email_service.send_recovery_email",
            side_effect=lambda to, _url, **_kw: calls.append(to),
        ):
            r_missing = client.post("/api/v1/auth/forgot-password", json={"email": missing_email})
            r_existing = client.post("/api/v1/auth/forgot-password", json={"email": email})
            # Cooldown suppresses second send while returning identical 200 payload
            r_cooldown = client.post("/api/v1/auth/forgot-password", json={"email": email})

        assert r_missing.status_code == r_existing.status_code == r_cooldown.status_code == 200
        assert r_missing.json() == r_existing.json() == r_cooldown.json()
        assert len(calls) == 1

        # Definite delivery rejection invalidates token and still returns uniform 200
        orig_cooldown = settings.RECOVERY_EMAIL_COOLDOWN_SECONDS
        settings.RECOVERY_EMAIL_COOLDOWN_SECONDS = 0
        try:
            with patch(
                "app.services.recovery_service.email_service.send_recovery_email",
                side_effect=EmailDeliveryError("SMTP rejected", definite=True),
            ):
                r_fail_def = client.post("/api/v1/auth/forgot-password", json={"email": email})
            assert r_fail_def.status_code == 200
            assert r_fail_def.json() == r_missing.json()

            db.expire_all()
            latest_def = (
                db.query(PasswordResetToken)
                .filter(PasswordResetToken.user_id == user_id)
                .order_by(PasswordResetToken.id.desc())
                .first()
            )
            assert latest_def.invalidated_at is not None

            # Uncertain delivery failure (e.g., timeout after DATA) RETAINS token so a queued link works
            with patch(
                "app.services.recovery_service.email_service.send_recovery_email",
                side_effect=EmailDeliveryError("SMTP timeout", definite=False),
            ):
                r_fail_unc = client.post("/api/v1/auth/forgot-password", json={"email": email})
            assert r_fail_unc.status_code == 200
            assert r_fail_unc.json() == r_missing.json()

            db.expire_all()
            latest_unc = (
                db.query(PasswordResetToken)
                .filter(PasswordResetToken.user_id == user_id)
                .order_by(PasswordResetToken.id.desc())
                .first()
            )
            assert latest_unc.id != latest_def.id
            assert latest_unc.invalidated_at is None
        finally:
            settings.RECOVERY_EMAIL_COOLDOWN_SECONDS = orig_cooldown

        # Hourly cap suppresses additional sends while returning identical 200
        # (3 tokens have already been created above for this email in the last hour)
        forgot_password_rate_limiter.reset()
        orig_cooldown = settings.RECOVERY_EMAIL_COOLDOWN_SECONDS
        settings.RECOVERY_EMAIL_COOLDOWN_SECONDS = 0
        extra_calls: list[str] = []
        try:
            with patch(
                "app.services.recovery_service.email_service.send_recovery_email",
                side_effect=lambda to, _url, **_kw: extra_calls.append(to),
            ):
                r_cap = client.post("/api/v1/auth/forgot-password", json={"email": email})
            assert r_cap.status_code == 200
            assert r_cap.json() == r_missing.json()
            assert extra_calls == []
        finally:
            settings.RECOVERY_EMAIL_COOLDOWN_SECONDS = orig_cooldown

        # Per-IP rate limiting (5 per 15 min)
        _reset_limiters()
        for i in range(5):
            r = client.post("/api/v1/auth/forgot-password", json={"email": f"u{i}@example.com"})
            assert r.status_code == 200
        r_429 = client.post("/api/v1/auth/forgot-password", json={"email": "u6@example.com"})
        assert r_429.status_code == 429
        assert "Retry-After" in r_429.headers
    finally:
        db.close()


def test_legacy_google_recovery_preserves_reset_flag_and_issues_no_jwt():
    """Valid email token + matching Google ID token links google_sub, keeps reset flag, no JWT."""
    _reset_limiters()
    original_client_id = settings.GOOGLE_CLIENT_ID
    settings.GOOGLE_CLIENT_ID = TEST_CLIENT_ID
    db = SessionLocal()
    try:
        user, email = _create_user(db, prefix="legacy_g", reset_required=True, google_sub=None)
        user_id = user.id
        sub = f"recovered-sub-{uuid.uuid4().hex[:8]}"
        sent_urls: list[str] = []

        orig_cooldown = settings.RECOVERY_EMAIL_COOLDOWN_SECONDS
        settings.RECOVERY_EMAIL_COOLDOWN_SECONDS = 0
        try:
            with patch(
                "app.services.recovery_service.email_service.send_recovery_email",
                side_effect=lambda _to, url, **_kw: sent_urls.append(url),
            ):
                client.post("/api/v1/auth/forgot-password", json={"email": email})
                tok = _extract_token(sent_urls[-1])

                # Wrong Google email -> 403, not linked
                with patch(
                    "app.core.security.google_id_token.verify_oauth2_token",
                    return_value=_make_google_claims("wrong@example.com", sub),
                ):
                    r_wrong = client.post(
                        "/api/v1/auth/recover-google",
                        json={"token": tok, "id_token": "mock-id-tok"},
                    )
                    assert r_wrong.status_code == 403, r_wrong.text

                # Unverified Google email -> 401, not linked
                with patch(
                    "app.core.security.google_id_token.verify_oauth2_token",
                    return_value=_make_google_claims(email, sub, email_verified=False),
                ):
                    r_unv = client.post(
                        "/api/v1/auth/recover-google",
                        json={"token": tok, "id_token": "mock-id-tok"},
                    )
                    assert r_unv.status_code == 401, r_unv.text

                # Valid matching Google identity -> 200, NO JWT, password_reset_required stays True!
                with patch(
                    "app.core.security.google_id_token.verify_oauth2_token",
                    return_value=_make_google_claims(email, sub, email_verified=True),
                ):
                    r_ok = client.post(
                        "/api/v1/auth/recover-google",
                        json={"token": tok, "id_token": "mock-id-tok"},
                    )
                    assert r_ok.status_code == 200, r_ok.text
                    assert "access_token" not in r_ok.text

            db.expire_all()
            linked = db.query(User).filter(User.id == user_id).first()
            assert linked.google_sub == sub
            assert linked.password_reset_required is True  # Preserved!

            # Normal Google sign-in now works
            with patch(
                "app.core.security.google_id_token.verify_oauth2_token",
                return_value=_make_google_claims(email, sub, email_verified=True),
            ):
                r_login = client.post("/api/v1/auth/google", json={"id_token": "mock-id-tok"})
                assert r_login.status_code == 200, r_login.text
                assert r_login.json()["user"]["id"] == user_id
        finally:
            settings.RECOVERY_EMAIL_COOLDOWN_SECONDS = orig_cooldown
    finally:
        settings.GOOGLE_CLIENT_ID = original_client_id
        db.close()


def test_google_recovery_rejects_already_linked_accounts():
    """Rejects linking when target account or Google sub is already linked elsewhere."""
    _reset_limiters()
    original_client_id = settings.GOOGLE_CLIENT_ID
    settings.GOOGLE_CLIENT_ID = TEST_CLIENT_ID
    db = SessionLocal()
    try:
        user1, email1 = _create_user(db, prefix="link1", reset_required=True, google_sub="existing-sub-1")
        user2, email2 = _create_user(db, prefix="link2", reset_required=True, google_sub=None)
        sent_urls: list[str] = []

        orig_cooldown = settings.RECOVERY_EMAIL_COOLDOWN_SECONDS
        settings.RECOVERY_EMAIL_COOLDOWN_SECONDS = 0
        try:
            with patch(
                "app.services.recovery_service.email_service.send_recovery_email",
                side_effect=lambda _to, url, **_kw: sent_urls.append(url),
            ):
                client.post("/api/v1/auth/forgot-password", json={"email": email1})
                tok1 = _extract_token(sent_urls[-1])
                client.post("/api/v1/auth/forgot-password", json={"email": email2})
                tok2 = _extract_token(sent_urls[-1])

            # Target user1 already linked to a different Google sub -> 409
            with patch(
                "app.core.security.google_id_token.verify_oauth2_token",
                return_value=_make_google_claims(email1, "different-sub-999"),
            ):
                r1 = client.post("/api/v1/auth/recover-google", json={"token": tok1, "id_token": "mock"})
                assert r1.status_code == 409, r1.text

            # Google sub already owned by user1 cannot be linked to user2 -> 409
            with patch(
                "app.core.security.google_id_token.verify_oauth2_token",
                return_value=_make_google_claims(email2, "existing-sub-1"),
            ):
                r2 = client.post("/api/v1/auth/recover-google", json={"token": tok2, "id_token": "mock"})
                assert r2.status_code == 409, r2.text
        finally:
            settings.RECOVERY_EMAIL_COOLDOWN_SECONDS = orig_cooldown
    finally:
        settings.GOOGLE_CLIENT_ID = original_client_id
        db.close()


def test_concurrent_token_consumption_and_google_linking():
    """Only one concurrent consumer succeeds; concurrent Google linking enforces unique sub."""
    db = SessionLocal()
    try:
        user, email = _create_user(db, prefix="race_tok", reset_required=True)
        user_id = user.id
        sent_urls: list[str] = []
        with patch(
            "app.services.recovery_service.email_service.send_recovery_email",
            side_effect=lambda _to, url, **_kw: sent_urls.append(url),
        ):
            recovery_service.request_password_reset(db, email)
        raw_token = _extract_token(sent_urls[-1])

        results: list[bool] = []
        lock = threading.Lock()
        barrier = threading.Barrier(2)

        def worker(pw: str):
            wdb = SessionLocal()
            try:
                barrier.wait()
                ok, _ = recovery_service.reset_password_with_token(wdb, raw_token, pw)
                with lock:
                    results.append(ok)
            finally:
                wdb.close()

        t1 = threading.Thread(target=worker, args=("ConcurrentPasswordOne!1",))
        t2 = threading.Thread(target=worker, args=("ConcurrentPasswordTwo!2",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert results.count(True) == 1
        assert results.count(False) == 1
        db.expire_all()
        assert db.query(User).filter(User.id == user_id).first().password_reset_required is False

        # Concurrent Google linking race: two different users try to link the same google_sub
        u_a, email_a = _create_user(db, prefix="race_ga", reset_required=True, google_sub=None)
        u_b, email_b = _create_user(db, prefix="race_gb", reset_required=True, google_sub=None)
        ua_id, ub_id = u_a.id, u_b.id
        shared_sub = f"shared-race-sub-{uuid.uuid4().hex[:8]}"
        g_urls: dict[str, str] = {}
        with patch(
            "app.services.recovery_service.email_service.send_recovery_email",
            side_effect=lambda to, url, **_kw: g_urls.__setitem__(to, url),
        ):
            w1 = SessionLocal()
            w2 = SessionLocal()
            try:
                recovery_service.request_password_reset(w1, email_a)
                recovery_service.request_password_reset(w2, email_b)
            finally:
                w1.close()
                w2.close()

        tok_a = _extract_token(g_urls[email_a])
        tok_b = _extract_token(g_urls[email_b])
        g_results: list[tuple[bool, str | None]] = []
        g_barrier = threading.Barrier(2)

        def google_worker(tok: str, addr: str):
            wdb = SessionLocal()
            try:
                g_barrier.wait()
                ok, err_code, _ = recovery_service.recover_google_with_token(
                    wdb, tok, _make_google_claims(addr, shared_sub, email_verified=True)
                )
                with lock:
                    g_results.append((ok, err_code))
            finally:
                wdb.close()

        gt1 = threading.Thread(target=google_worker, args=(tok_a, email_a))
        gt2 = threading.Thread(target=google_worker, args=(tok_b, email_b))
        gt1.start()
        gt2.start()
        gt1.join()
        gt2.join()

        assert sum(1 for ok, _ in g_results if ok) == 1
        assert sum(1 for ok, code in g_results if not ok and code == "already_linked") == 1
        db.expire_all()
        linked_users = db.query(User).filter(User.id.in_([ua_id, ub_id]), User.google_sub == shared_sub).all()
        assert len(linked_users) == 1
        assert linked_users[0].password_reset_required is True
    finally:
        db.close()


def test_concurrent_recovery_issuance_preserves_delivered_link():
    """Two simultaneous requests for the same email serialize; only one link is issued and stays valid."""
    db = SessionLocal()
    try:
        user, email = _create_user(db, prefix="race_issue", reset_required=True)
        user_id = user.id
        sent_urls: list[str] = []
        errors: list[BaseException] = []
        lock = threading.Lock()
        barrier = threading.Barrier(2)

        def capture(to_email: str, url: str, **_kwargs):
            with lock:
                sent_urls.append(url)

        def requester():
            wdb = SessionLocal()
            try:
                barrier.wait()
                recovery_service.request_password_reset(wdb, email)
            except BaseException as exc:
                with lock:
                    errors.append(exc)
            finally:
                wdb.close()

        with patch(
            "app.services.recovery_service.email_service.send_recovery_email",
            side_effect=capture,
        ):
            t1 = threading.Thread(target=requester)
            t2 = threading.Thread(target=requester)
            t1.start()
            t2.start()
            t1.join()
            t2.join()

        assert not errors, f"Worker thread errors: {errors}"
        assert len(sent_urls) == 1
        db.expire_all()
        tokens = db.query(PasswordResetToken).filter(PasswordResetToken.user_id == user_id).all()
        assert len(tokens) == 1
        assert tokens[0].invalidated_at is None
        assert tokens[0].token_hash == hash_recovery_token(_extract_token(sent_urls[0]))
    finally:
        db.close()


def test_email_providers_mocked_and_production_validation():
    """SMTP, Resend, console gating, and production fail-fast validation work without secrets."""
    orig_env = settings.ENVIRONMENT
    orig_provider = settings.EMAIL_PROVIDER
    orig_from = settings.EMAIL_FROM_ADDRESS
    orig_host = settings.SMTP_HOST
    orig_use_ssl = settings.SMTP_USE_SSL
    orig_key = settings.RESEND_API_KEY
    orig_dev_log = settings.DEV_LOG_RECOVERY_LINKS
    try:
        # 1. Mock SMTP (explicitly disable SSL and guard SMTP_SSL against real connections)
        settings.ENVIRONMENT = "development"
        settings.EMAIL_PROVIDER = "smtp"
        settings.EMAIL_FROM_ADDRESS = "noreply@example.com"
        settings.SMTP_HOST = "localhost"
        settings.SMTP_USE_SSL = False
        with (
            patch("app.services.email_service.smtplib.SMTP") as mock_smtp,
            patch(
                "app.services.email_service.smtplib.SMTP_SSL",
                side_effect=AssertionError("Unexpected smtplib.SMTP_SSL call when SMTP_USE_SSL=False"),
            ),
        ):
            email_service.send_recovery_email("user@example.com", "https://app.example.com/reset-password#token=abc")
            mock_smtp.assert_called_once()

        # 1b. Mock SMTP_SSL path when SMTP_USE_SSL=True
        settings.SMTP_USE_SSL = True
        with (
            patch("app.services.email_service.smtplib.SMTP_SSL") as mock_smtp_ssl,
            patch(
                "app.services.email_service.smtplib.SMTP",
                side_effect=AssertionError("Unexpected smtplib.SMTP call when SMTP_USE_SSL=True"),
            ),
        ):
            email_service.send_recovery_email("user@example.com", "https://app.example.com/reset-password#token=abc")
            mock_smtp_ssl.assert_called_once()
        settings.SMTP_USE_SSL = False

        # 2. Mock Resend (200 ok, 422 definite rejection, 503 uncertain)
        settings.EMAIL_PROVIDER = "resend"
        settings.RESEND_API_KEY = "test-resend-key"
        mock_resp = MagicMock(status_code=200)
        with patch("app.services.email_service.httpx.post", return_value=mock_resp) as mock_post:
            email_service.send_recovery_email("user@example.com", "https://app.example.com/reset-password#token=abc")
            mock_post.assert_called_once()

        with patch("app.services.email_service.httpx.post", return_value=MagicMock(status_code=422)):
            try:
                email_service.send_recovery_email("user@example.com", "https://app.example.com/reset-password#token=abc")
                assert False, "Expected EmailDeliveryError for HTTP 422"
            except EmailDeliveryError as exc:
                assert exc.definite is True

        with patch("app.services.email_service.httpx.post", return_value=MagicMock(status_code=503)):
            try:
                email_service.send_recovery_email("user@example.com", "https://app.example.com/reset-password#token=abc")
                assert False, "Expected EmailDeliveryError for HTTP 503"
            except EmailDeliveryError as exc:
                assert exc.definite is False

        # 3. Console hides link unless DEV_LOG_RECOVERY_LINKS=true; forbidden in prod
        settings.EMAIL_PROVIDER = "console"
        settings.DEV_LOG_RECOVERY_LINKS = False
        logs: list[str] = []

        class Cap(logging.Handler):
            def emit(self, record):
                logs.append(record.getMessage())

        h = Cap()
        logging.getLogger().addHandler(h)
        try:
            secret_tok = "SHOULD_NOT_APPEAR_IN_LOGS_TOKEN_123456"
            email_service.send_recovery_email("user@example.com", f"https://app.example.com/reset-password#token={secret_tok}")
            assert secret_tok not in "\n".join(logs)
        finally:
            logging.getLogger().removeHandler(h)

        # Production rejects disabled, console, http://, and missing creds
        for bad in (
            Settings(ENVIRONMENT="production", EMAIL_PROVIDER="disabled"),
            Settings(ENVIRONMENT="production", EMAIL_PROVIDER="console"),
            Settings(
                ENVIRONMENT="production",
                EMAIL_PROVIDER="smtp",
                EMAIL_FROM_ADDRESS="a@b.com",
                SMTP_HOST="smtp.example.com",
                FRONTEND_BASE_URL="http://insecure.example.com",
            ),
            Settings(
                ENVIRONMENT="production",
                EMAIL_PROVIDER="resend",
                EMAIL_FROM_ADDRESS="a@b.com",
                FRONTEND_BASE_URL="https://app.example.com",
                RESEND_API_KEY="",
            ),
        ):
            try:
                validate_email_configuration(bad)
                assert False, f"Expected RuntimeError for {bad.EMAIL_PROVIDER}"
            except RuntimeError as exc:
                assert "FATAL" in str(exc)

        # Valid production config passes
        validate_email_configuration(
            Settings(
                ENVIRONMENT="production",
                EMAIL_PROVIDER="smtp",
                EMAIL_FROM_ADDRESS="noreply@docmind.ai",
                SMTP_HOST="smtp.example.com",
                SMTP_USE_TLS=True,
                FRONTEND_BASE_URL="https://app.docmind.ai",
                DEV_LOG_RECOVERY_LINKS=False,
            )
        )
    finally:
        settings.ENVIRONMENT = orig_env
        settings.EMAIL_PROVIDER = orig_provider
        settings.EMAIL_FROM_ADDRESS = orig_from
        settings.SMTP_HOST = orig_host
        settings.SMTP_USE_SSL = orig_use_ssl
        settings.RESEND_API_KEY = orig_key
        settings.DEV_LOG_RECOVERY_LINKS = orig_dev_log


def test_password_reset_tokens_migration_idempotent():
    """Additive password_reset_tokens migration creates table and composite index idempotently."""
    with tempfile.TemporaryDirectory() as tmpdir:
        temp_engine = create_engine(
            f"sqlite:///{Path(tmpdir) / 'mig.db'}",
            connect_args={"check_same_thread": False},
        )
        try:
            with temp_engine.begin() as conn:
                conn.exec_driver_sql(
                    "CREATE TABLE users (id INTEGER PRIMARY KEY, email VARCHAR NOT NULL UNIQUE)"
                )
            ensure_password_reset_tokens_table(temp_engine)
            ensure_password_reset_tokens_table(temp_engine)
            with temp_engine.connect() as conn:
                insp = inspect(conn)
                assert insp.has_table("password_reset_tokens")
                idxs = {i["name"] for i in insp.get_indexes("password_reset_tokens")}
                assert "ix_password_reset_tokens_email_created_at" in idxs
        finally:
            temp_engine.dispose()


def test_startup_validates_email_before_migrating_legacy_db():
    """Production email validation fails startup before password_reset_required migrates legacy DB."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "startup_order.db"
        temp_engine = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False},
        )
        try:
            with temp_engine.begin() as conn:
                conn.exec_driver_sql(
                    "CREATE TABLE users ("
                    "id INTEGER PRIMARY KEY, full_name VARCHAR NOT NULL, "
                    "email VARCHAR NOT NULL UNIQUE, hashed_password VARCHAR NOT NULL)"
                )
                conn.exec_driver_sql(
                    "INSERT INTO users (full_name, email, hashed_password) VALUES "
                    "('Legacy', 'legacy@example.com', '$pbkdf2-sha256$29000$fake$legacy')"
                )

            secret_val = "SuperSecretProdKeyValue_2026_Unique!"
            bad_prod = Settings(
                ENVIRONMENT="production",
                SECRET_KEY=secret_val,
                EMAIL_PROVIDER="disabled",
                FRONTEND_BASE_URL="https://app.docmind.ai",
                SMTP_PASSWORD="should-not-leak-smtp-password",
                RESEND_API_KEY="should-not-leak-resend-key",
            )
            try:
                run_startup_checks_and_init(
                    bad_prod,
                    init_db_fn=lambda: ensure_users_password_reset_required_column(temp_engine),
                )
                assert False, "Expected RuntimeError for disabled email provider in production"
            except RuntimeError as exc:
                err_text = str(exc)
                assert "FATAL" in err_text
                assert secret_val not in err_text
                assert "should-not-leak-smtp-password" not in err_text
                assert "should-not-leak-resend-key" not in err_text

            # Database must remain completely untouched
            with temp_engine.connect() as conn:
                insp = inspect(conn)
                assert "password_reset_required" not in {c["name"] for c in insp.get_columns("users")}
                assert not insp.has_table(SCHEMA_MIGRATIONS_TABLE)

            # With valid production email settings, startup succeeds and migrates atomically
            good_prod = Settings(
                ENVIRONMENT="production",
                SECRET_KEY=secret_val,
                EMAIL_PROVIDER="smtp",
                EMAIL_FROM_ADDRESS="noreply@docmind.ai",
                SMTP_HOST="smtp.example.com",
                SMTP_USE_TLS=True,
                FRONTEND_BASE_URL="https://app.docmind.ai",
                DEV_LOG_RECOVERY_LINKS=False,
            )
            run_startup_checks_and_init(
                good_prod,
                init_db_fn=lambda: ensure_users_password_reset_required_column(
                    temp_engine, settings_obj=good_prod
                ),
            )
            with temp_engine.connect() as conn:
                rows = conn.exec_driver_sql(
                    "SELECT email, password_reset_required FROM users"
                ).fetchall()
                assert rows == [("legacy@example.com", 1)]
        finally:
            temp_engine.dispose()


def test_smtp_transport_security_and_local_mailpit_rules():
    """Remote plaintext SMTP rejected in all envs; local Mailpit allowed only in non-prod; TLS verifies certs."""
    import ssl

    # Non-production rejects remote plaintext SMTP
    try:
        validate_email_configuration(
            Settings(
                ENVIRONMENT="development",
                EMAIL_PROVIDER="smtp",
                SMTP_HOST="smtp.example.com",
                SMTP_USE_TLS=False,
                SMTP_USE_SSL=False,
            )
        )
        assert False, "Expected RuntimeError for remote plaintext SMTP in development"
    except RuntimeError as exc:
        assert "non-local" in str(exc).lower()

    # Production rejects plaintext even for localhost and rejects malformed https:// origin
    for bad_prod in (
        Settings(
            ENVIRONMENT="production",
            EMAIL_PROVIDER="smtp",
            EMAIL_FROM_ADDRESS="noreply@docmind.ai",
            SMTP_HOST="localhost",
            SMTP_USE_TLS=False,
            SMTP_USE_SSL=False,
            FRONTEND_BASE_URL="https://app.docmind.ai",
        ),
        Settings(
            ENVIRONMENT="production",
            EMAIL_PROVIDER="smtp",
            EMAIL_FROM_ADDRESS="noreply@docmind.ai",
            SMTP_HOST="smtp.example.com",
            SMTP_USE_TLS=True,
            FRONTEND_BASE_URL="https://",
        ),
    ):
        try:
            validate_email_configuration(bad_prod)
            assert False, f"Expected RuntimeError for {bad_prod.FRONTEND_BASE_URL} / {bad_prod.SMTP_HOST}"
        except RuntimeError as exc:
            assert "FATAL" in str(exc)

    # Non-production permits explicit local development hosts (Mailpit, localhost, loopback)
    for local_host in ("localhost", "127.0.0.1", "::1", "mailpit", "mailhog"):
        validate_email_configuration(
            Settings(
                ENVIRONMENT="development",
                EMAIL_PROVIDER="smtp",
                SMTP_HOST=local_host,
                SMTP_USE_TLS=False,
                SMTP_USE_SSL=False,
            )
        )

    # Runtime guard blocks plaintext remote SMTP even if settings mutated after startup
    orig_env = settings.ENVIRONMENT
    orig_provider = settings.EMAIL_PROVIDER
    orig_from = settings.EMAIL_FROM_ADDRESS
    orig_host = settings.SMTP_HOST
    orig_tls = settings.SMTP_USE_TLS
    orig_ssl = settings.SMTP_USE_SSL
    orig_user = settings.SMTP_USERNAME
    orig_pw = settings.SMTP_PASSWORD
    try:
        settings.ENVIRONMENT = "staging"
        settings.EMAIL_PROVIDER = "smtp"
        settings.EMAIL_FROM_ADDRESS = "noreply@docmind.ai"
        settings.SMTP_HOST = "smtp.remote.example.com"
        settings.SMTP_USE_TLS = False
        settings.SMTP_USE_SSL = False
        settings.SMTP_USERNAME = "smtp-user"
        settings.SMTP_PASSWORD = "never-leak-this-smtp-password"
        with patch("app.services.email_service.smtplib.SMTP") as mock_smtp:
            try:
                email_service.send_recovery_email("u@example.com", "https://app.example.com/reset-password#token=abc")
                assert False, "Expected EmailDeliveryError for remote plaintext SMTP"
            except EmailDeliveryError as exc:
                assert exc.definite is True
                assert "never-leak-this-smtp-password" not in str(exc)
            mock_smtp.assert_not_called()

        # TLS enabled uses a cert-verifying SSLContext (CERT_REQUIRED, check_hostname=True)
        settings.SMTP_USE_TLS = True
        with patch("app.services.email_service.smtplib.SMTP") as mock_smtp:
            server = mock_smtp.return_value.__enter__.return_value
            email_service.send_recovery_email("u@example.com", "https://app.example.com/reset-password#token=abc")
            server.starttls.assert_called_once()
            ctx = server.starttls.call_args.kwargs["context"]
            assert ctx.verify_mode == ssl.CERT_REQUIRED
            assert ctx.check_hostname is True
    finally:
        settings.ENVIRONMENT = orig_env
        settings.EMAIL_PROVIDER = orig_provider
        settings.EMAIL_FROM_ADDRESS = orig_from
        settings.SMTP_HOST = orig_host
        settings.SMTP_USE_TLS = orig_tls
        settings.SMTP_USE_SSL = orig_ssl
        settings.SMTP_USERNAME = orig_user
        settings.SMTP_PASSWORD = orig_pw


def test_docker_compose_forwards_email_settings_and_port_3000():
    """docker-compose.yml forwards all required runtime email vars and targets port 3000."""
    compose_text = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    required_vars = (
        "EMAIL_PROVIDER=",
        "EMAIL_FROM_ADDRESS=",
        "EMAIL_FROM_NAME=",
        "FRONTEND_BASE_URL=${FRONTEND_BASE_URL:-http://localhost:3000}",
        "RECOVERY_TOKEN_EXPIRE_MINUTES=",
        "RECOVERY_EMAIL_COOLDOWN_SECONDS=",
        "RECOVERY_EMAIL_HOURLY_LIMIT=",
        "DEV_LOG_RECOVERY_LINKS=",
        "SMTP_HOST=",
        "SMTP_PORT=",
        "SMTP_USERNAME=",
        "SMTP_PASSWORD=",
        "SMTP_USE_TLS=",
        "SMTP_USE_SSL=",
        "RESEND_API_KEY=",
    )
    for var in required_vars:
        assert var in compose_text, f"Missing {var} in docker-compose.yml"

    # Frontend build args must contain only public VITE_GOOGLE_CLIENT_ID (never SMTP/Resend secrets)
    frontend_section = compose_text.split("frontend:", 1)[1]
    assert "SMTP_PASSWORD" not in frontend_section
    assert "RESEND_API_KEY" not in frontend_section
    assert "VITE_GOOGLE_CLIENT_ID" in frontend_section


def test_forgot_password_queues_background_task():
    """Endpoint dispatches recovery work via BackgroundTasks rather than blocking synchronously."""
    _reset_limiters()
    from fastapi import BackgroundTasks
    from app.api.v1.endpoints.auth import forgot_password
    from app.schemas.auth import ForgotPasswordSchema

    tasks = BackgroundTasks()
    payload = ForgotPasswordSchema(email="timing_test@example.com")
    resp = forgot_password(payload, tasks)
    assert resp["status"] == "success"
    assert len(tasks.tasks) == 1
    assert tasks.tasks[0].func == recovery_service.request_password_reset_in_background
    assert tasks.tasks[0].args == ("timing_test@example.com",)


def test_jwt_token_version_revocation_on_recovery_and_compatibility():
    """Password reset and legacy Google linking revoke prior JWTs via atomic token_version."""
    from datetime import timedelta
    from jose import jwt as jose_jwt
    from app.core.security import create_access_token

    _reset_limiters()
    original_client_id = settings.GOOGLE_CLIENT_ID
    settings.GOOGLE_CLIENT_ID = TEST_CLIENT_ID
    orig_cooldown = settings.RECOVERY_EMAIL_COOLDOWN_SECONDS
    orig_hourly = settings.RECOVERY_EMAIL_HOURLY_LIMIT
    settings.RECOVERY_EMAIL_COOLDOWN_SECONDS = 0
    settings.RECOVERY_EMAIL_HOURLY_LIMIT = 10
    db = SessionLocal()
    try:
        user, email = _create_user(db, prefix="tokver", reset_required=False, pw="InitialPass!2026")
        user_id = user.id

        # Normal login returns a versioned JWT that works on /me
        login_res = client.post("/api/v1/auth/login", json={"email": email, "password": "InitialPass!2026"})
        assert login_res.status_code == 200, login_res.text
        old_token = login_res.json()["access_token"]
        decoded = jose_jwt.decode(old_token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        assert decoded.get("ver") == 0
        assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {old_token}"}).status_code == 200

        # Pre-revocation JWT missing 'ver' claim is treated as version 0
        legacy_no_ver = jose_jwt.encode(
            {"sub": str(user_id), "exp": int(time.time()) + 3600},
            settings.SECRET_KEY,
            algorithm=settings.ALGORITHM,
        )
        assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {legacy_no_ver}"}).status_code == 200

        # Malformed 'ver' claims rejected with 401
        for bad_ver in (-1, "0", True, 0.5, None):
            bad_tok = jose_jwt.encode(
                {"sub": str(user_id), "exp": int(time.time()) + 3600, "ver": bad_ver},
                settings.SECRET_KEY,
                algorithm=settings.ALGORITHM,
            )
            assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {bad_tok}"}).status_code == 401

        # Password reset increments token_version and revokes both old_token and legacy_no_ver
        sent_urls: list[str] = []
        with patch(
            "app.services.recovery_service.email_service.send_recovery_email",
            side_effect=lambda _to, url, **_kw: sent_urls.append(url),
        ):
            client.post("/api/v1/auth/forgot-password", json={"email": email})
            tok_reset = _extract_token(sent_urls[-1])

        r_reset = client.post(
            "/api/v1/auth/reset-password",
            json={"token": tok_reset, "new_password": "NewStrongPassword!2026"},
        )
        assert r_reset.status_code == 200
        assert "access_token" not in r_reset.text

        db.expire_all()
        assert db.query(User).filter(User.id == user_id).first().token_version == 1
        assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {old_token}"}).status_code == 401
        assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {legacy_no_ver}"}).status_code == 401

        # New login issues ver=1 JWT which works immediately
        login_res2 = client.post("/api/v1/auth/login", json={"email": email, "password": "NewStrongPassword!2026"})
        assert login_res2.status_code == 200
        v1_token = login_res2.json()["access_token"]
        assert jose_jwt.decode(v1_token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])["ver"] == 1
        assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {v1_token}"}).status_code == 200

        # Non-legacy account (password_reset_required=False) must NOT link Google via /recover-google
        with patch(
            "app.services.recovery_service.email_service.send_recovery_email",
            side_effect=lambda _to, url, **_kw: sent_urls.append(url),
        ):
            client.post("/api/v1/auth/forgot-password", json={"email": email})
            tok_nonlegacy = _extract_token(sent_urls[-1])

        new_sub = f"rev-sub-{uuid.uuid4().hex[:8]}"
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=_make_google_claims(email, new_sub, email_verified=True),
        ):
            r_nonlegacy = client.post(
                "/api/v1/auth/recover-google",
                json={"token": tok_nonlegacy, "id_token": "mock-id-tok"},
            )
            assert r_nonlegacy.status_code == 400, r_nonlegacy.text
            assert r_nonlegacy.json()["detail"] == "Invalid or expired recovery token."

        db.expire_all()
        assert db.query(User).filter(User.id == user_id).first().google_sub is None

        # Legacy Google account recovery linking (password_reset_required=True, google_sub=None -> sub)
        # increments token_version to 2 and leaves password_reset_required=True
        db.query(User).filter(User.id == user_id).update(
            {User.password_reset_required: True}, synchronize_session=False
        )
        db.commit()
        with patch(
            "app.services.recovery_service.email_service.send_recovery_email",
            side_effect=lambda _to, url, **_kw: sent_urls.append(url),
        ):
            client.post("/api/v1/auth/forgot-password", json={"email": email})
            tok_google = _extract_token(sent_urls[-1])

        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=_make_google_claims(email, new_sub, email_verified=True),
        ):
            r_g = client.post(
                "/api/v1/auth/recover-google",
                json={"token": tok_google, "id_token": "mock-id-tok"},
            )
            assert r_g.status_code == 200
            assert "access_token" not in r_g.text

        db.expire_all()
        assert db.query(User).filter(User.id == user_id).first().token_version == 2
        assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {v1_token}"}).status_code == 401

        # Fresh v2 token works
        v2_token = create_access_token(
            subject=user_id, expires_delta=timedelta(minutes=5), token_version=2
        )
        assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {v2_token}"}).status_code == 200

        # Concurrent token checks while version increments do not error; post-commit token is 401
        with patch(
            "app.services.recovery_service.email_service.send_recovery_email",
            side_effect=lambda _to, url, **_kw: sent_urls.append(url),
        ):
            client.post("/api/v1/auth/forgot-password", json={"email": email})
            tok_race = _extract_token(sent_urls[-1])

        statuses: list[int] = []
        errors: list[BaseException] = []
        lock = threading.Lock()
        barrier = threading.Barrier(2)

        def resetter():
            wdb = SessionLocal()
            try:
                barrier.wait()
                recovery_service.reset_password_with_token(wdb, tok_race, "RaceFinalPassword!2026")
            except BaseException as exc:
                with lock:
                    errors.append(exc)
            finally:
                wdb.close()

        def checker():
            try:
                barrier.wait()
                r = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {v2_token}"})
                with lock:
                    statuses.append(r.status_code)
            except BaseException as exc:
                with lock:
                    errors.append(exc)

        t1 = threading.Thread(target=resetter)
        t2 = threading.Thread(target=checker)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        assert not errors, f"Worker thread errors: {errors}"
        assert len(statuses) == 1
        assert all(s in (200, 401) for s in statuses)
        assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {v2_token}"}).status_code == 401
    finally:
        settings.GOOGLE_CLIENT_ID = original_client_id
        settings.RECOVERY_EMAIL_COOLDOWN_SECONDS = orig_cooldown
        settings.RECOVERY_EMAIL_HOURLY_LIMIT = orig_hourly
        db.close()


def test_token_version_migration_idempotent():
    """Additive token_version migration sets default 0 for existing rows without altering hashes."""
    with tempfile.TemporaryDirectory() as tmpdir:
        temp_engine = create_engine(
            f"sqlite:///{Path(tmpdir) / 'tokver_mig.db'}",
            connect_args={"check_same_thread": False},
        )
        try:
            with temp_engine.begin() as conn:
                conn.exec_driver_sql(
                    "CREATE TABLE users (id INTEGER PRIMARY KEY, email VARCHAR NOT NULL UNIQUE, "
                    "hashed_password VARCHAR NOT NULL)"
                )
                conn.exec_driver_sql(
                    "INSERT INTO users (email, hashed_password) VALUES "
                    "('u1@example.com', '$pbkdf2-sha256$29000$fake$h1')"
                )
            ensure_users_token_version_column(temp_engine)
            ensure_users_token_version_column(temp_engine)
            with temp_engine.connect() as conn:
                cols = {c["name"] for c in inspect(conn).get_columns("users")}
                assert "token_version" in cols
                rows = conn.exec_driver_sql(
                    "SELECT email, hashed_password, token_version FROM users"
                ).fetchall()
                assert rows == [("u1@example.com", "$pbkdf2-sha256$29000$fake$h1", 0)]
        finally:
            temp_engine.dispose()


def test_google_only_account_blocked_from_password_reset_without_disclosure():
    """Google-only accounts receive generic 200 on forgot-password with zero email/token issued."""
    _reset_limiters()
    orig_cooldown = settings.RECOVERY_EMAIL_COOLDOWN_SECONDS
    settings.RECOVERY_EMAIL_COOLDOWN_SECONDS = 0
    db = SessionLocal()
    try:
        g_user, g_email = _create_user(
            db, prefix="google_only", reset_required=False, google_sub=f"gonly-{uuid.uuid4().hex[:8]}"
        )
        g_id = g_user.id
        orig_hash = g_user.hashed_password
        pw_user, pw_email = _create_user(db, prefix="pw_only", reset_required=False, google_sub=None)

        sent_to: list[str] = []
        with patch(
            "app.services.recovery_service.email_service.send_recovery_email",
            side_effect=lambda to, _url, **_kw: sent_to.append(to),
        ):
            r_g = client.post("/api/v1/auth/forgot-password", json={"email": g_email})
            r_pw = client.post("/api/v1/auth/forgot-password", json={"email": pw_email})
            r_missing = client.post(
                "/api/v1/auth/forgot-password", json={"email": f"none_{uuid.uuid4().hex[:6]}@example.com"}
            )

        assert r_g.status_code == r_pw.status_code == r_missing.status_code == 200
        assert r_g.json() == r_pw.json() == r_missing.json()
        assert sent_to == [pw_email]
        assert (
            db.query(PasswordResetToken).filter(PasswordResetToken.user_id == g_id).count() == 0
        )

        # Defense-in-depth: even a pre-existing valid token row for a Google-only account is rejected
        from datetime import timedelta
        raw_tok = f"google-only-tok-{uuid.uuid4().hex}"
        db.add(
            PasswordResetToken(
                user_id=g_id,
                email=g_email,
                token_hash=hash_recovery_token(raw_tok),
                expires_at=_utc_now_naive() + timedelta(minutes=15),
                created_at=_utc_now_naive(),
            )
        )
        db.commit()
        r_reset = client.post(
            "/api/v1/auth/reset-password",
            json={"token": raw_tok, "new_password": "ShouldNotWorkPassword!2026"},
        )
        assert r_reset.status_code == 400
        assert r_reset.json()["detail"] == "Invalid or expired recovery token."
        db.expire_all()
        assert db.query(User).filter(User.id == g_id).first().hashed_password == orig_hash
    finally:
        settings.RECOVERY_EMAIL_COOLDOWN_SECONDS = orig_cooldown
        db.close()


def test_recovery_token_never_logged_and_console_restricted_to_local_dev():
    """Console provider/link output is forbidden outside local dev and never logged to app.log."""
    import io
    from app.core.logging import LOG_FORMAT, SanitizingFormatter

    # Non-local environments (staging, qa, production) reject console and DEV_LOG_RECOVERY_LINKS=true
    for env_name in ("staging", "qa", "production", "prod"):
        for bad_cfg in (
            Settings(ENVIRONMENT=env_name, EMAIL_PROVIDER="console", DEV_LOG_RECOVERY_LINKS=False),
            Settings(
                ENVIRONMENT=env_name,
                EMAIL_PROVIDER="smtp",
                EMAIL_FROM_ADDRESS="noreply@example.com",
                SMTP_HOST="smtp.example.com",
                SMTP_USE_TLS=True,
                FRONTEND_BASE_URL="https://app.example.com",
                DEV_LOG_RECOVERY_LINKS=True,
            ),
        ):
            try:
                validate_email_configuration(bad_cfg)
                raise AssertionError(f"Expected RuntimeError for env={env_name}, provider={bad_cfg.EMAIL_PROVIDER}")
            except RuntimeError as exc:
                assert "FATAL" in str(exc)

    orig_env = settings.ENVIRONMENT
    orig_provider = settings.EMAIL_PROVIDER
    orig_dev_log = settings.DEV_LOG_RECOVERY_LINKS
    secret_tok = f"SECRET_RECOVERY_TOKEN_{uuid.uuid4().hex}"
    reset_url = f"http://localhost:3000/reset-password#token={secret_tok}"
    try:
        # Runtime guard rejects console in staging
        settings.ENVIRONMENT = "staging"
        settings.EMAIL_PROVIDER = "console"
        settings.DEV_LOG_RECOVERY_LINKS = True
        try:
            email_service.send_recovery_email("u@example.com", reset_url)
            raise AssertionError("Expected EmailDeliveryError in staging console mode")
        except EmailDeliveryError as exc:
            assert exc.definite is True
            assert secret_tok not in str(exc)

        # In explicit local dev with DEV_LOG_RECOVERY_LINKS=true:
        # token goes ONLY to stdout, NEVER to application logger handlers (app.log)
        settings.ENVIRONMENT = "development"
        settings.EMAIL_PROVIDER = "console"
        settings.DEV_LOG_RECOVERY_LINKS = True

        log_records: list[str] = []

        class _LogCap(logging.Handler):
            def emit(self, record):
                log_records.append(record.getMessage())

        h = _LogCap()
        logging.getLogger("app.services.email_service").addHandler(h)
        fake_stdout = io.StringIO()
        try:
            with patch("app.services.email_service.sys.stdout", fake_stdout):
                email_service.send_recovery_email("u@example.com", reset_url)
        finally:
            logging.getLogger("app.services.email_service").removeHandler(h)

        assert secret_tok in fake_stdout.getvalue()
        assert secret_tok not in "\n".join(log_records)

        # Defense-in-depth: SanitizingFormatter redacts accidental #token= in messages & exceptions
        fmt = SanitizingFormatter(LOG_FORMAT)
        stream = io.StringIO()
        sh = logging.StreamHandler(stream)
        sh.setFormatter(fmt)
        tlog = logging.getLogger("test_w4b2_redact")
        tlog.handlers.clear()
        tlog.propagate = False
        tlog.setLevel(logging.INFO)
        tlog.addHandler(sh)
        try:
            raise RuntimeError(f"Delivery failed for {reset_url}")
        except RuntimeError:
            tlog.error(f"Oops {reset_url}", exc_info=True)
        out = stream.getvalue()
        assert secret_tok not in out
        assert "#token=[REDACTED]" in out
    finally:
        settings.ENVIRONMENT = orig_env
        settings.EMAIL_PROVIDER = orig_provider
        settings.DEV_LOG_RECOVERY_LINKS = orig_dev_log


def test_inactive_and_malformed_recovery_tokens_rejected_safely():
    """Inactive accounts cannot request/consume recovery tokens; malformed tokens fail safely."""
    _reset_limiters()
    orig_cooldown = settings.RECOVERY_EMAIL_COOLDOWN_SECONDS
    settings.RECOVERY_EMAIL_COOLDOWN_SECONDS = 0
    db = SessionLocal()
    try:
        user, email = _create_user(db, prefix="inactive_rec", reset_required=False)
        user_id = user.id
        db.query(User).filter(User.id == user_id).update(
            {User.is_active: False}, synchronize_session=False
        )
        db.commit()

        sent_to: list[str] = []
        with patch(
            "app.services.recovery_service.email_service.send_recovery_email",
            side_effect=lambda to, _url, **_kw: sent_to.append(to),
        ):
            r_req = client.post("/api/v1/auth/forgot-password", json={"email": email})
        assert r_req.status_code == 200
        assert sent_to == []

        # Direct token row for inactive user must also be rejected generically
        from datetime import timedelta
        raw_tok = f"inactive-tok-{uuid.uuid4().hex}"
        db.add(
            PasswordResetToken(
                user_id=user_id,
                email=email,
                token_hash=hash_recovery_token(raw_tok),
                expires_at=_utc_now_naive() + timedelta(minutes=15),
                created_at=_utc_now_naive(),
            )
        )
        db.commit()
        r_reset = client.post(
            "/api/v1/auth/reset-password",
            json={"token": raw_tok, "new_password": "NewStrongPassword!2026"},
        )
        assert r_reset.status_code == 400
        assert r_reset.json()["detail"] == "Invalid or expired recovery token."

        # Malformed / whitespace / oversized tokens fail safely
        for bad_tok in ("", "   ", "short", "x" * 300):
            r_bad = client.post(
                "/api/v1/auth/reset-password",
                json={"token": bad_tok, "new_password": "NewStrongPassword!2026"},
            )
            assert r_bad.status_code in (400, 422), r_bad.text
    finally:
        settings.RECOVERY_EMAIL_COOLDOWN_SECONDS = orig_cooldown
        db.close()


if __name__ == "__main__":
    tests = [
        test_account_recovery_uses_isolated_database,
        test_valid_password_recovery_clears_reset_flag_and_stores_hashed_token,
        test_expired_invalid_and_superseded_tokens,
        test_email_enumeration_prevention_rate_limits_and_delivery_failure,
        test_legacy_google_recovery_preserves_reset_flag_and_issues_no_jwt,
        test_google_recovery_rejects_already_linked_accounts,
        test_concurrent_token_consumption_and_google_linking,
        test_concurrent_recovery_issuance_preserves_delivered_link,
        test_email_providers_mocked_and_production_validation,
        test_password_reset_tokens_migration_idempotent,
        test_startup_validates_email_before_migrating_legacy_db,
        test_smtp_transport_security_and_local_mailpit_rules,
        test_docker_compose_forwards_email_settings_and_port_3000,
        test_forgot_password_queues_background_task,
        test_jwt_token_version_revocation_on_recovery_and_compatibility,
        test_token_version_migration_idempotent,
        test_google_only_account_blocked_from_password_reset_without_disclosure,
        test_recovery_token_never_logged_and_console_restricted_to_local_dev,
        test_inactive_and_malformed_recovery_tokens_rejected_safely,
    ]
    for fn in tests:
        print(f"--- Running {fn.__name__} ---")
        fn()
        print(f"✓ {fn.__name__} PASSED")
    print(f"\nALL {len(tests)} ACCOUNT RECOVERY TESTS PASSED!")
