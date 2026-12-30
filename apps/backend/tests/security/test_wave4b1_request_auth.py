"""Regression tests for Wave 4B-1 Request Boundary & Authentication Hardening.

Covers:
1. Pre-multipart ASGI request-body size limiter (CWE-400):
   - Below limit, exactly at limit, and one byte above limit.
   - Missing Content-Length and misleadingly small Content-Length.
   - Chunked body delivery.
   - Confirms downstream multipart parsing / route handler is never invoked when oversized.
   - Preserves unrelated routes and disconnect handling.
   - Nginx client_max_body_size matches backend effective limit.
2. Fail-fast SECRET_KEY validation in every environment:
   - Missing, empty, whitespace, placeholder, fallback, and short keys rejected.
   - Strong key accepted; secret value never leaked in error text.
   - docker-compose.yml requires non-empty SECRET_KEY (${SECRET_KEY:?...}).
   - create_access_token and get_current_user refuse empty SECRET_KEY.
3. Secure forwarded-header trust:
   - Default-disabled ignores X-Forwarded-For / X-Real-IP.
   - Enabled with empty TRUSTED_PROXY_IPS trusts no peer.
   - Untrusted peer spoofing headers is ignored.
   - Trusted peer with spoofed leftmost X-Forwarded-For resolves rightmost untrusted IP.
   - Nginx config overwrites X-Forwarded-For and X-Real-IP with $remote_addr.
4. Inactive-account enforcement:
   - Inactive (False and NULL) accounts blocked from password login (401 generic).
   - Inactive (False and NULL) accounts blocked from Google login (401 generic).
   - Inactive accounts holding an already-issued valid JWT blocked on protected routes (401 generic).
   - Active accounts remain unaffected.
"""

import asyncio
import secrets
import sys
import uuid
from pathlib import Path
from unittest.mock import patch

from fastapi import Request
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.core.config import (
    PROJECT_ROOT,
    Settings,
    settings,
    validate_secret_key_configuration,
)
from app.core.middleware import UploadBodySizeLimitMiddleware
from app.core.security import (
    InMemoryRateLimiter,
    create_access_token,
    get_password_hash,
    login_rate_limiter,
)
from app.db.models import User
from app.db.session import SessionLocal
from app.main import app

client = TestClient(app)


def _run_asgi_upload(
    body_chunks: list[bytes],
    headers: list[tuple[bytes, bytes]] | None = None,
    path: str = "/api/v1/documents/upload",
    method: str = "POST",
    disconnect_after: int | None = None,
) -> tuple[int | None, bytes, bool]:
    """Invoke UploadBodySizeLimitMiddleware directly over a synthetic ASGI stream."""
    downstream_called = {"value": False}
    sent_messages: list[dict] = []

    async def fake_downstream(scope, receive, send):
        downstream_called["value"] = True
        while True:
            msg = await receive()
            if msg["type"] == "http.disconnect":
                return
            if not msg.get("more_body", False):
                break
        await send({
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"application/json")],
        })
        await send({"type": "http.response.body", "body": b'{"ok":true}', "more_body": False})

    middleware = UploadBodySizeLimitMiddleware(fake_downstream)
    idx = {"i": 0}

    async def receive():
        if disconnect_after is not None and idx["i"] >= disconnect_after:
            return {"type": "http.disconnect"}
        if idx["i"] < len(body_chunks):
            chunk = body_chunks[idx["i"]]
            idx["i"] += 1
            more = idx["i"] < len(body_chunks)
            return {"type": "http.request", "body": chunk, "more_body": more}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        sent_messages.append(msg)

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": headers or [],
    }
    asyncio.run(middleware(scope, receive, send))

    status_code = None
    body = b""
    for m in sent_messages:
        if m["type"] == "http.response.start":
            status_code = m["status"]
        elif m["type"] == "http.response.body":
            body += m.get("body", b"")
    return status_code, body, downstream_called["value"]


def _make_request(peer_ip: str, headers: dict[str, str] | None = None) -> Request:
    raw_headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/auth/login",
        "headers": raw_headers,
        "client": (peer_ip, 12345),
    }
    return Request(scope)


def _create_user(db, prefix: str, *, is_active=True, google_sub: str | None = None, password: str = "StrongPassword123!"):
    user = User(
        full_name=f"Wave4B1 {prefix}",
        email=f"{prefix}_{uuid.uuid4().hex[:8]}@example.com",
        hashed_password=get_password_hash(password),
        is_active=True if is_active is None else is_active,
        google_sub=google_sub,
    )
    db.add(user)
    db.commit()
    if is_active is None:
        # Bypass SQLAlchemy INSERT default=True to simulate a true SQL NULL row
        db.query(User).filter(User.id == user.id).update({User.is_active: None}, synchronize_session=False)
        db.commit()
    db.refresh(user)
    return user


def test_wave4b1_uses_isolated_database():
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    prod_db = (PROJECT_ROOT / "data" / "docmind.db").resolve()
    configured_db = Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve()
    assert configured_db == isolated_db.resolve()
    assert configured_db != prod_db


def test_asgi_body_limiter_boundaries_and_spoofed_content_length():
    with (
        patch.object(settings, "MAX_UPLOAD_SIZE_BYTES", 100),
        patch.object(settings, "MAX_UPLOAD_MULTIPART_OVERHEAD_BYTES", 20),
    ):
        effective = 120

        # Below limit
        st, _, _ = _run_asgi_upload([b"A" * 100], [(b"content-length", b"100")])
        assert st == 200

        # Exactly at limit
        st, _, _ = _run_asgi_upload([b"B" * effective], [(b"content-length", str(effective).encode())])
        assert st == 200

        # One byte above limit (declared) -> fast-rejected before downstream even called
        st, body, called = _run_asgi_upload(
            [b"C" * (effective + 1)],
            [(b"content-length", str(effective + 1).encode())],
        )
        assert st == 413
        assert called is False
        assert b"exceeds maximum allowed upload size" in body

        # Missing Content-Length, oversized chunked stream -> rejected with 413 mid-stream
        st, _, _ = _run_asgi_upload([b"D" * 50, b"E" * 50, b"F" * 21], headers=[])
        assert st == 413

        # Misleadingly small Content-Length (claims 10 bytes, sends 121 bytes) -> rejected with 413
        st, _, _ = _run_asgi_upload(
            [b"G" * 60, b"H" * 61],
            headers=[(b"content-length", b"10")],
        )
        assert st == 413

        # Disconnect handling cleanly exits without error
        st, _, _ = _run_asgi_upload([b"I" * 10, b"J" * 10], disconnect_after=1)
        assert st is None

        # Unrelated route is never limited
        st, _, called = _run_asgi_upload(
            [b"K" * 500],
            headers=[(b"content-length", b"500")],
            path="/api/v1/chat/query",
        )
        assert st == 200 and called is True

    # Live app check: unauthenticated oversized upload returns 413 before auth dependency & multipart parsing
    with (
        patch.object(settings, "MAX_UPLOAD_SIZE_BYTES", 64),
        patch.object(settings, "MAX_UPLOAD_MULTIPART_OVERHEAD_BYTES", 32),
        patch("starlette.requests.Request.form") as mock_form,
    ):
        resp = client.post(
            "/api/v1/documents/upload",
            content=b"X" * 200,
            headers={"Content-Type": "multipart/form-data; boundary=testbound"},
        )
        assert resp.status_code == 413, resp.text
        mock_form.assert_not_called()

    # Live app check: streamed multipart upload with NO Content-Length (misleading/missing) MUST return 413 (not 400)
    def _chunk_stream():
        yield b"--testbound\r\nContent-Disposition: form-data; name=\"file\"; filename=\"big.txt\"\r\n\r\n"
        yield b"X" * 150
        yield b"\r\n--testbound--\r\n"

    with (
        patch.object(settings, "MAX_UPLOAD_SIZE_BYTES", 64),
        patch.object(settings, "MAX_UPLOAD_MULTIPART_OVERHEAD_BYTES", 32),
    ):
        resp_stream = client.post(
            "/api/v1/documents/upload",
            content=_chunk_stream(),
            headers={"Content-Type": "multipart/form-data; boundary=testbound"},
        )
        assert resp_stream.status_code == 413, resp_stream.text
        assert "exceeds maximum allowed upload size" in resp_stream.json()["detail"]

    # Nginx client_max_body_size matches backend effective upload limit (51m = 50MB + 1MB overhead)
    nginx_conf = (PROJECT_ROOT / "infra" / "docker" / "nginx.conf").read_text(encoding="utf-8")
    assert "client_max_body_size 51m;" in nginx_conf


def test_secret_key_fail_fast_in_all_environments():
    compose_text = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "SECRET_KEY=${SECRET_KEY:?" in compose_text

    strong_key = secrets.token_urlsafe(32)
    bad_keys = [
        "",
        "   ",
        Settings().INSECURE_FALLBACK_SECRET,
        "replace-this-with-a-super-secret-key-change-in-production",
        "changeme",
        "short-key",
    ]
    for env_name in ("development", "staging", "production"):
        for bad_key in bad_keys:
            cfg = Settings(ENVIRONMENT=env_name, SECRET_KEY=bad_key)
            try:
                validate_secret_key_configuration(cfg)
                raise AssertionError(f"Expected RuntimeError for env={env_name}, bad key len={len(bad_key)}")
            except RuntimeError as err:
                msg = str(err)
                assert "FATAL" in msg
                if bad_key.strip():
                    assert bad_key.strip() not in msg

        validate_secret_key_configuration(Settings(ENVIRONMENT=env_name, SECRET_KEY=strong_key))

    # Empty SECRET_KEY refuses signing and verification without reaching jwt.decode
    orig_secret = settings.SECRET_KEY
    db = SessionLocal()
    try:
        active_user = _create_user(db, "empty_secret_guard", is_active=True)
        token = create_access_token(subject=active_user.id, token_version=int(active_user.token_version or 0))
        ok_resp = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert ok_resp.status_code == 200, ok_resp.text

        settings.SECRET_KEY = ""
        try:
            create_access_token(subject=active_user.id, token_version=0)
            raise AssertionError("Expected RuntimeError when signing with empty SECRET_KEY")
        except RuntimeError:
            pass
        with patch("app.api.deps.jwt.decode") as mock_decode:
            r = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
            assert r.status_code == 401
            mock_decode.assert_not_called()
    finally:
        settings.SECRET_KEY = orig_secret
        db.close()


def test_forwarded_header_trust_allowlist_and_nginx():
    orig_trust = settings.TRUST_PROXY_HEADERS
    orig_proxies = settings.TRUSTED_PROXY_IPS
    try:
        # 1. Default disabled ignores spoofed headers
        settings.TRUST_PROXY_HEADERS = False
        settings.TRUSTED_PROXY_IPS = "10.0.0.2"
        req = _make_request("10.0.0.2", {"X-Forwarded-For": "203.0.113.10", "X-Real-IP": "203.0.113.11"})
        assert InMemoryRateLimiter.resolve_client_ip(req) == "10.0.0.2"

        # 2. Enabled with empty TRUSTED_PROXY_IPS trusts NO peer
        settings.TRUST_PROXY_HEADERS = True
        settings.TRUSTED_PROXY_IPS = ""
        assert InMemoryRateLimiter.resolve_client_ip(req) == "10.0.0.2"

        # 3. Untrusted peer cannot spoof headers
        settings.TRUSTED_PROXY_IPS = "10.0.0.0/24"
        untrusted = _make_request("198.51.100.7", {"X-Forwarded-For": "203.0.113.20"})
        assert InMemoryRateLimiter.resolve_client_ip(untrusted) == "198.51.100.7"

        # 4. Trusted peer walks RIGHT-TO-LEFT, ignoring spoofed leftmost client value
        spoofed_left = _make_request(
            "10.0.0.5",
            {"X-Forwarded-For": "1.2.3.4, 203.0.113.55, 10.0.0.2"},
        )
        assert InMemoryRateLimiter.resolve_client_ip(spoofed_left) == "203.0.113.55"

        # 5. X-Real-IP fallback from trusted peer works when X-Forwarded-For absent
        real_ip_req = _make_request("10.0.0.5", {"X-Real-IP": "203.0.113.77"})
        assert InMemoryRateLimiter.resolve_client_ip(real_ip_req) == "203.0.113.77"
    finally:
        settings.TRUST_PROXY_HEADERS = orig_trust
        settings.TRUSTED_PROXY_IPS = orig_proxies

    nginx_conf = (PROJECT_ROOT / "infra" / "docker" / "nginx.conf").read_text(encoding="utf-8")
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in nginx_conf
    assert "proxy_set_header X-Real-IP $remote_addr;" in nginx_conf
    assert "$proxy_add_x_forwarded_for" not in nginx_conf


def test_inactive_account_restrictions_password_google_and_jwt():
    db = SessionLocal()
    orig_client_id = settings.GOOGLE_CLIENT_ID
    try:
        login_rate_limiter.reset()
        settings.GOOGLE_CLIENT_ID = "test-google-client-id.apps.googleusercontent.com"

        pw = "ValidStrongPassword!2026"
        active_user = _create_user(db, "active_u", is_active=True, google_sub="sub-active-1", password=pw)
        inactive_false = _create_user(db, "inactive_f", is_active=False, google_sub="sub-inactive-f", password=pw)
        inactive_null = _create_user(db, "inactive_n", is_active=None, google_sub="sub-inactive-n", password=pw)

        # Active user succeeds on password login, JWT access, and Google login
        r_active = client.post("/api/v1/auth/login", json={"email": active_user.email, "password": pw})
        assert r_active.status_code == 200, r_active.text
        active_tok = r_active.json()["access_token"]
        assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {active_tok}"}).status_code == 200

        with patch(
            "app.api.v1.endpoints.auth.verify_google_id_token",
            return_value={"sub": "sub-active-1", "email": active_user.email, "name": "Active"},
        ):
            assert client.post("/api/v1/auth/google", json={"id_token": "tok"}).status_code == 200

        # Inactive users (False and NULL) get generic 401 on password login (no status disclosure)
        for u in (inactive_false, inactive_null):
            r_pw = client.post("/api/v1/auth/login", json={"email": u.email, "password": pw})
            assert r_pw.status_code == 401, r_pw.text
            assert r_pw.json()["detail"] == "Incorrect email or password"

            # Already-issued JWT fails with generic 401
            issued_tok = create_access_token(subject=u.id, token_version=int(u.token_version or 0))
            r_me = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {issued_tok}"})
            assert r_me.status_code == 401, r_me.text
            assert r_me.json()["detail"] == "Could not validate authentication credentials"

            # Google login fails with generic 401
            with patch(
                "app.api.v1.endpoints.auth.verify_google_id_token",
                return_value={"sub": u.google_sub, "email": u.email, "name": "Inactive"},
            ):
                r_g = client.post("/api/v1/auth/google", json={"id_token": "tok"})
                assert r_g.status_code == 401, r_g.text
                assert r_g.json()["detail"] == "Invalid or expired Google authentication credentials"

        # Deactivating a previously active user immediately invalidates their existing token
        active_user.is_active = False
        db.commit()
        assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {active_tok}"}).status_code == 401

        # Google signup IntegrityError fallback must also reject inactive existing user
        from sqlalchemy.exc import IntegrityError
        from app.services.auth_service import auth_service

        real_get_sub = auth_service.get_user_by_google_sub
        sub_calls = {"n": 0}

        def _race_get_sub(session, sub):
            sub_calls["n"] += 1
            if sub_calls["n"] == 1:
                return None
            return real_get_sub(session, sub)

        with (
            patch.object(type(auth_service), "get_user_by_google_sub", side_effect=_race_get_sub),
            patch.object(db, "commit", side_effect=IntegrityError("dup", {}, Exception("unique"))),
        ):
            race_user, race_err = auth_service.google_authenticate(
                db,
                {
                    "sub": inactive_false.google_sub,
                    "email": f"race_{uuid.uuid4().hex[:8]}@example.com",
                    "name": "Race",
                },
            )
            assert race_user is None
            assert race_err == "inactive_account"
    finally:
        settings.GOOGLE_CLIENT_ID = orig_client_id
        login_rate_limiter.reset()
        db.close()


if __name__ == "__main__":
    tests = [
        test_wave4b1_uses_isolated_database,
        test_asgi_body_limiter_boundaries_and_spoofed_content_length,
        test_secret_key_fail_fast_in_all_environments,
        test_forwarded_header_trust_allowlist_and_nginx,
        test_inactive_account_restrictions_password_google_and_jwt,
    ]
    for fn in tests:
        print(f"--- Running {fn.__name__} ---")
        fn()
        print(f"✓ {fn.__name__} PASSED")
    print(f"\nALL {len(tests)} WAVE 4B-1 REQUEST & AUTH HARDENING TESTS PASSED!")
