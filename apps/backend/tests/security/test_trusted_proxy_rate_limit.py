"""Isolated regression tests for trusted-proxy configuration and rate-limiting hardening.

Covers:
1. Startup validation (TRUST_PROXY_HEADERS=false allowed; true rejects unset, empty,
   whitespace, malformed entries, and wildcard CIDRs without echoing raw values).
2. Valid IPv4, IPv6, IPv4 CIDR, IPv6 CIDR, and IPv4-mapped IPv6 peer matching.
3. Runtime defense-in-depth: unset/empty/malformed/wildcard TRUSTED_PROXY_IPS logs a
   warning, ignores forwarding headers, and keeps per-peer rate limiting active.
4. Spoofed X-Forwarded-For / X-Real-IP handling (disabled mode, untrusted peer,
   trusted peer right-to-left walk, malformed hop fail-closed).
5. Independent per-client rate-limit buckets behind a trusted proxy and safe fallback
   when request.client is None.
"""

import sys
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from starlette.requests import Request

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.core import security as security_mod
from app.core.config import (
    PROJECT_ROOT,
    Settings,
    parse_trusted_proxy_networks,
    settings,
    validate_trusted_proxy_configuration,
)
from app.core.security import InMemoryRateLimiter
from app.main import run_startup_checks_and_init


def _make_request(peer_ip: str | None, headers: dict[str, str] | None = None) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/auth/login",
        "headers": raw_headers,
        "client": (peer_ip, 12345) if peer_ip is not None else None,
    }
    return Request(scope)


def _assert_429(limiter: InMemoryRateLimiter, req: Request) -> None:
    try:
        limiter.check_rate_limit(req)
        raise AssertionError("Expected HTTP 429 rate limit exception")
    except HTTPException as err:
        assert err.status_code == 429
        assert "Retry-After" in (err.headers or {})


def test_uses_isolated_database():
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    prod_db = (PROJECT_ROOT / "data" / "docmind.db").resolve()
    configured_db = Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve()
    assert configured_db == isolated_db.resolve()
    assert configured_db != prod_db


def test_startup_validation_trusted_proxy_config():
    # Disabled mode leaves startup unchanged even with empty or malformed TRUSTED_PROXY_IPS
    for val in ("", "   ", "not-an-ip", "0.0.0.0/0"):
        validate_trusted_proxy_configuration(
            Settings(TRUST_PROXY_HEADERS=False, TRUSTED_PROXY_IPS=val)
        )

    # Enabled mode rejects unset/empty/whitespace/comma-only
    for empty_val in ("", "   ", ", ,"):
        try:
            validate_trusted_proxy_configuration(
                Settings(TRUST_PROXY_HEADERS=True, TRUSTED_PROXY_IPS=empty_val)
            )
            raise AssertionError(f"Expected RuntimeError for empty TRUSTED_PROXY_IPS={empty_val!r}")
        except RuntimeError as err:
            assert "FATAL" in str(err)

    # Enabled mode rejects malformed entries and wildcard CIDRs without echoing raw value
    bad_values = (
        "not-an-ip",
        "999.999.999.999",
        "10.0.0.0/33",
        "2001:db8::/129",
        "10.0.0.2, bad-proxy-secret",
        "0.0.0.0/0",
        "::/0",
        "10.0.0.1/0",
        "10.0.0.2, 0.0.0.0/0",
        "2001:db8::1, ::/0",
    )
    for bad_val in bad_values:
        try:
            validate_trusted_proxy_configuration(
                Settings(TRUST_PROXY_HEADERS=True, TRUSTED_PROXY_IPS=bad_val)
            )
            raise AssertionError(f"Expected RuntimeError for bad TRUSTED_PROXY_IPS={bad_val!r}")
        except RuntimeError as err:
            msg = str(err)
            assert "FATAL" in msg
            assert "bad-proxy-secret" not in msg

        # run_startup_checks_and_init must fail before invoking init_db
        init_called = False

        def _fail_if_called():
            nonlocal init_called
            init_called = True

        bad_cfg = Settings(
            SECRET_KEY="A" * 48,
            ENVIRONMENT="development",
            EMAIL_PROVIDER="disabled",
            TRUST_PROXY_HEADERS=True,
            TRUSTED_PROXY_IPS=bad_val,
        )
        try:
            run_startup_checks_and_init(bad_cfg, init_db_fn=_fail_if_called)
            raise AssertionError("Expected run_startup_checks_and_init to fail")
        except RuntimeError:
            assert not init_called

    # Valid IPv4, IPv6, CIDR, and mixed entries succeed
    for good_val in (
        "10.0.0.2",
        "2001:db8::1",
        "10.0.0.0/24",
        "2001:db8::/32",
        "10.0.0.2, 172.16.0.0/12, 2001:db8::1, fd00::/8",
    ):
        nets = parse_trusted_proxy_networks(good_val)
        assert len(nets) >= 1
        validate_trusted_proxy_configuration(
            Settings(TRUST_PROXY_HEADERS=True, TRUSTED_PROXY_IPS=good_val)
        )


def test_runtime_empty_malformed_and_wildcard_keep_peer_rate_limiting_active():
    orig_trust = settings.TRUST_PROXY_HEADERS
    orig_proxies = settings.TRUSTED_PROXY_IPS
    orig_warn = security_mod._last_proxy_warning_state
    try:
        settings.TRUST_PROXY_HEADERS = True
        for bad_val, expected_reason in (
            ("", "empty"),
            ("   ,  ", "empty"),
            ("10.0.0.0/33", "invalid or contains a wildcard CIDR"),
            ("10.0.0.2, garbage", "invalid or contains a wildcard CIDR"),
            ("0.0.0.0/0", "invalid or contains a wildcard CIDR"),
            ("::/0", "invalid or contains a wildcard CIDR"),
        ):
            security_mod._last_proxy_warning_state = None
            settings.TRUSTED_PROXY_IPS = bad_val
            limiter = InMemoryRateLimiter(requests_per_minute=2, window_seconds=60)
            with patch.object(security_mod._security_logger, "warning") as mock_warn:
                r1 = _make_request("198.51.100.9", {"X-Forwarded-For": "203.0.113.1"})
                r2 = _make_request("198.51.100.9", {"X-Forwarded-For": "203.0.113.2"})
                r3 = _make_request("198.51.100.9", {"X-Forwarded-For": "203.0.113.3"})
                assert InMemoryRateLimiter.resolve_client_ip(r1) == "198.51.100.9"
                limiter.check_rate_limit(r1)
                limiter.check_rate_limit(r2)
                _assert_429(limiter, r3)
                assert mock_warn.call_count == 1
                assert expected_reason in mock_warn.call_args.args[0]
    finally:
        settings.TRUST_PROXY_HEADERS = orig_trust
        settings.TRUSTED_PROXY_IPS = orig_proxies
        security_mod._last_proxy_warning_state = orig_warn


def test_direct_and_spoofed_headers_and_ipv4_ipv6_matching():
    orig_trust = settings.TRUST_PROXY_HEADERS
    orig_proxies = settings.TRUSTED_PROXY_IPS
    try:
        # 1. Default disabled ignores spoofed headers and enforces per-peer limit
        settings.TRUST_PROXY_HEADERS = False
        settings.TRUSTED_PROXY_IPS = "10.0.0.0/24"
        limiter = InMemoryRateLimiter(requests_per_minute=2, window_seconds=60)
        d1 = _make_request("198.51.100.10", {"X-Forwarded-For": "1.1.1.1", "X-Real-IP": "2.2.2.2"})
        d2 = _make_request("198.51.100.10", {"X-Forwarded-For": "3.3.3.3", "X-Real-IP": "4.4.4.4"})
        d3 = _make_request("198.51.100.10", {"X-Forwarded-For": "5.5.5.5"})
        assert InMemoryRateLimiter.resolve_client_ip(d1) == "198.51.100.10"
        limiter.check_rate_limit(d1)
        limiter.check_rate_limit(d2)
        _assert_429(limiter, d3)

        # 2. Valid IPv4 CIDR, IPv6 address/CIDR, and IPv4-mapped IPv6 matching
        settings.TRUST_PROXY_HEADERS = True
        settings.TRUSTED_PROXY_IPS = "10.0.0.0/24, 2001:db8::/32"

        # Untrusted peer spoofing XFF stays locked to its own IP
        untrusted = _make_request("198.51.100.42", {"X-Forwarded-For": "203.0.113.10"})
        assert InMemoryRateLimiter.resolve_client_ip(untrusted) == "198.51.100.42"

        # Trusted IPv4 proxy walks right-to-left, ignoring spoofed leftmost value
        v4_chain = _make_request("10.0.0.5", {"X-Forwarded-For": "1.2.3.4, 203.0.113.55, 10.0.0.2"})
        assert InMemoryRateLimiter.resolve_client_ip(v4_chain) == "203.0.113.55"

        # Trusted IPv6 proxy resolves IPv6 client (outside trusted CIDR) and canonicalizes representation
        v6_chain = _make_request("2001:db8::9", {"X-Forwarded-For": "2001:0db9:0001::000a, 2001:db8::2"})
        assert InMemoryRateLimiter.resolve_client_ip(v6_chain) == "2001:db9:1::a"

        # Dual-stack IPv4-mapped IPv6 peer matches IPv4 CIDR allowlist
        mapped_peer = _make_request("::ffff:10.0.0.8", {"X-Forwarded-For": "203.0.113.88"})
        assert InMemoryRateLimiter.resolve_client_ip(mapped_peer) == "203.0.113.88"

        # Malformed hop in XFF fails closed to canonical peer_ip (does not skip left to spoofed IP)
        bad_hop = _make_request("10.0.0.5", {"X-Forwarded-For": "1.2.3.4, not-an-ip, 10.0.0.2"})
        assert InMemoryRateLimiter.resolve_client_ip(bad_hop) == "10.0.0.5"

        # Distinct real clients behind a trusted proxy have independent rate-limit buckets
        proxy_limiter = InMemoryRateLimiter(requests_per_minute=2, window_seconds=60)
        client_a = _make_request("10.0.0.5", {"X-Forwarded-For": "1.1.1.1, 203.0.113.100"})
        client_b = _make_request("10.0.0.5", {"X-Forwarded-For": "2.2.2.2, 203.0.113.200"})
        proxy_limiter.check_rate_limit(client_a)
        proxy_limiter.check_rate_limit(client_a)
        _assert_429(proxy_limiter, client_a)
        # Client B is unaffected by Client A exhausting its bucket
        proxy_limiter.check_rate_limit(client_b)

        # Missing request.client falls back safely and remains rate-limited
        no_client = _make_request(None, {"X-Forwarded-For": "203.0.113.99"})
        assert InMemoryRateLimiter.resolve_client_ip(no_client) == "127.0.0.1"
    finally:
        settings.TRUST_PROXY_HEADERS = orig_trust
        settings.TRUSTED_PROXY_IPS = orig_proxies


if __name__ == "__main__":
    tests = [
        test_uses_isolated_database,
        test_startup_validation_trusted_proxy_config,
        test_runtime_empty_malformed_and_wildcard_keep_peer_rate_limiting_active,
        test_direct_and_spoofed_headers_and_ipv4_ipv6_matching,
    ]
    for fn in tests:
        print(f"--- Running {fn.__name__} ---")
        fn()
        print(f"✓ {fn.__name__} PASSED")
    print(f"\nALL {len(tests)} TRUSTED PROXY & RATE LIMITING TESTS PASSED!")
