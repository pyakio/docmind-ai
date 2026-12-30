from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Optional, Union, Any
import bcrypt as bcrypt_lib
from google.auth import exceptions as google_auth_exceptions
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token
from jose import jwt
from passlib.context import CryptContext
from app.core.config import settings

GOOGLE_OAUTH_ISSUERS = ("accounts.google.com", "https://accounts.google.com")
BCRYPT_HASH_PREFIXES = ("$2a$", "$2b$", "$2y$")
BCRYPT_MAX_BYTES = 72
PBKDF2_SHA256_PREFIX = "$pbkdf2-sha256$"
# OWASP Password Storage Cheat Sheet recommendation for PBKDF2-HMAC-SHA256
PBKDF2_SHA256_ROUNDS = 600_000

# Use PBKDF2-SHA256 exclusively via Passlib; legacy bcrypt hashes are verified directly
# via the bcrypt library to avoid Passlib 1.7.4 incompatibilities with bcrypt 5.0.0.
# Setting both default_rounds and min_rounds ensures new hashes use 600,000 iterations
# and weaker PBKDF2 hashes are transparently upgraded on login without downgrading
# stronger hashes.
pwd_context = CryptContext(
    schemes=["pbkdf2_sha256"],
    pbkdf2_sha256__default_rounds=PBKDF2_SHA256_ROUNDS,
    pbkdf2_sha256__min_rounds=PBKDF2_SHA256_ROUNDS,
    deprecated="auto",
)


def get_password_hash(password: str) -> str:
    """Generate a PBKDF2-SHA256 hash of the complete password without truncation."""
    return pwd_context.hash(str(password))


def verify_and_update_password(
    plain_password: str, hashed_password: str
) -> tuple[bool, Optional[str]]:
    """Verify the complete password and return (verified, upgraded_hash_if_needed).

    - Never truncates passwords or falls back to a prefix.
    - Never logs passwords or hashes.
    - Supports legacy bcrypt hashes directly via bcrypt.checkpw() when UTF-8 length <= 72
      bytes, immediately returning a full-length PBKDF2-SHA256 upgrade hash on success.
    """
    if not isinstance(plain_password, str) or not isinstance(hashed_password, str) or not hashed_password:
        return False, None

    try:
        if hashed_password.startswith(BCRYPT_HASH_PREFIXES):
            password_bytes = plain_password.encode("utf-8")
            if len(password_bytes) > BCRYPT_MAX_BYTES:
                return False, None
            if bcrypt_lib.checkpw(password_bytes, hashed_password.encode("utf-8")):
                return True, get_password_hash(plain_password)
            return False, None

        if hashed_password.startswith(PBKDF2_SHA256_PREFIX):
            verified, new_hash = pwd_context.verify_and_update(plain_password, hashed_password)
            return bool(verified), new_hash

        return False, None
    except (ValueError, TypeError):
        return False, None
    except Exception:
        return False, None


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Boolean compatibility wrapper around verify_and_update_password()."""
    verified, _ = verify_and_update_password(plain_password, hashed_password)
    return verified

def create_access_token(
    subject: Union[str, Any],
    expires_delta: Optional[timedelta] = None,
    token_version: int = 0,
) -> str:
    """Create JWT access token with expiration time and revocation version claim."""
    now_utc = datetime.now(timezone.utc)
    if expires_delta:
        expire = now_utc + expires_delta
    else:
        expire = now_utc + timedelta(
            minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES
        )
    if not (settings.SECRET_KEY or "").strip():
        raise RuntimeError("SECRET_KEY must be configured before signing authentication tokens.")
    to_encode = {"exp": expire, "sub": str(subject), "ver": int(token_version)}
    encoded_jwt = jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)
    return encoded_jwt


def verify_google_id_token(id_token_str: str, client_id: str) -> dict:
    """Verify a Google-issued OAuth2 ID token and return sanitized identity claims.

    Validates cryptographic signature, audience, issuer, expiry, email_verified == True,
    and presence of Google's stable subject identifier (sub) and email.
    Never logs or echoes raw tokens in error messages.
    """
    normalized_client_id = (client_id or "").strip()
    if not normalized_client_id:
        raise RuntimeError("GOOGLE_CLIENT_ID is not configured.")

    if not isinstance(id_token_str, str) or not id_token_str.strip():
        raise ValueError("Invalid or expired Google ID token.")

    try:
        claims = google_id_token.verify_oauth2_token(
            id_token_str.strip(),
            google_requests.Request(),
            audience=normalized_client_id,
        )
    except google_auth_exceptions.TransportError:
        raise
    except (google_auth_exceptions.GoogleAuthError, ValueError, TypeError, KeyError):
        raise ValueError("Invalid or expired Google ID token.")

    if not isinstance(claims, Mapping):
        raise ValueError("Invalid or expired Google ID token.")

    # Defense-in-depth validation of issuer, audience, expiry, email verification, and sub
    if claims.get("iss") not in GOOGLE_OAUTH_ISSUERS:
        raise ValueError("Invalid or expired Google ID token.")

    if claims.get("aud") != normalized_client_id:
        raise ValueError("Invalid or expired Google ID token.")

    try:
        exp_ts = float(claims.get("exp"))
    except (TypeError, ValueError):
        raise ValueError("Invalid or expired Google ID token.")
    if exp_ts <= time.time():
        raise ValueError("Invalid or expired Google ID token.")

    if claims.get("email_verified") is not True:
        raise ValueError("Invalid or expired Google ID token.")

    sub = claims.get("sub")
    email = claims.get("email")
    if not isinstance(sub, str) or not sub.strip():
        raise ValueError("Invalid or expired Google ID token.")
    if not isinstance(email, str) or "@" not in email.strip():
        raise ValueError("Invalid or expired Google ID token.")

    raw_name = claims.get("name")
    name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else "Google User"

    return {
        "sub": sub.strip(),
        "email": email.strip().lower(),
        "name": name,
    }

import ipaddress
import time
from collections import defaultdict
from threading import Lock
from fastapi import Request, HTTPException, status
from app.core.logging import get_logger

_security_logger = get_logger(__name__)
_proxy_warning_lock = Lock()
_last_proxy_warning_state: Optional[tuple[bool, str, str]] = None


def _normalize_ip(addr):
    """Canonicalize IPv4-mapped IPv6 addresses to IPv4 for consistent comparisons/keys."""
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _is_trusted_ip(addr, networks) -> bool:
    """Return True if addr (or its normalized IPv4-mapped form) lies in any trusted network."""
    norm = _normalize_ip(addr)
    return any(
        (addr.version == net.version and addr in net)
        or (norm.version == net.version and norm in net)
        for net in networks
    )


def _warn_proxy_config_once(reason: str, raw_value: str) -> None:
    """Log a static warning once per distinct misconfigured TRUSTED_PROXY_IPS state."""
    global _last_proxy_warning_state
    state = (True, reason, raw_value)
    with _proxy_warning_lock:
        if _last_proxy_warning_state == state:
            return
        _last_proxy_warning_state = state
    _security_logger.warning(
        f"[Security] TRUST_PROXY_HEADERS is enabled but TRUSTED_PROXY_IPS is {reason}; "
        "ignoring forwarding headers and keeping per-peer rate limiting active."
    )


class InMemoryRateLimiter:
    """Thread-safe, sliding-window in-process rate limiter for authentication endpoints.
    
    LIMITATION & ARCHITECTURAL SCOPE:
    This in-memory rate limiter tracks request timestamps per client IP in process memory.
    It is strictly designed for single-process deployments (such as default local or single-container runs).
    For horizontally scaled, multi-worker deployments (e.g., Gunicorn with multiple Uvicorn workers,
    Kubernetes pods), a distributed rate limiter backed by Redis or an API Gateway (Cloudflare, Nginx)
    must be utilized.
    """

    def __init__(self, requests_per_minute: int = 10, window_seconds: int = 60):
        self.requests_per_minute = requests_per_minute
        self.window_seconds = window_seconds
        self._records = defaultdict(list)
        self._lock = Lock()

    @staticmethod
    def resolve_client_ip(request: Request) -> str:
        """Resolve client IP safely based on trusted proxy allowlist configuration.

        Security Model:
        - When settings.TRUST_PROXY_HEADERS is False (default):
          The IP is extracted strictly from the direct TCP socket connection (request.client.host).
          Incoming X-Forwarded-For / X-Real-IP headers are ignored.
        - When settings.TRUST_PROXY_HEADERS is True:
          Forwarding headers are honored ONLY if request.client.host falls inside an explicitly
          configured non-wildcard IP/CIDR in settings.TRUSTED_PROXY_IPS. If TRUSTED_PROXY_IPS is
          empty, malformed, or contains wildcard CIDRs, a warning is logged and the direct peer IP
          is returned so rate limiting stays active and never trusts spoofed headers.
          X-Forwarded-For is walked RIGHT-TO-LEFT, skipping trusted proxies, failing closed to
          peer_ip on malformed hops, and returning the rightmost valid untrusted client IP —
          never the spoofable leftmost client entry.
        """
        from app.core.config import parse_trusted_proxy_networks, settings

        peer_ip = request.client.host if (request.client and request.client.host) else "127.0.0.1"

        if not settings.TRUST_PROXY_HEADERS:
            try:
                return str(_normalize_ip(ipaddress.ip_address(peer_ip)))
            except ValueError:
                return peer_ip

        raw_proxies = settings.TRUSTED_PROXY_IPS or ""
        try:
            trusted_networks = parse_trusted_proxy_networks(raw_proxies)
        except ValueError:
            _warn_proxy_config_once("invalid or contains a wildcard CIDR", raw_proxies)
            try:
                return str(_normalize_ip(ipaddress.ip_address(peer_ip)))
            except ValueError:
                return peer_ip

        if not trusted_networks:
            _warn_proxy_config_once("empty", raw_proxies)
            try:
                return str(_normalize_ip(ipaddress.ip_address(peer_ip)))
            except ValueError:
                return peer_ip

        try:
            peer_addr = ipaddress.ip_address(peer_ip)
        except ValueError:
            return peer_ip

        canonical_peer = str(_normalize_ip(peer_addr))
        if not _is_trusted_ip(peer_addr, trusted_networks):
            return canonical_peer

        forwarded_for = request.headers.get("x-forwarded-for")
        if forwarded_for:
            hops = [hop.strip() for hop in forwarded_for.split(",") if hop.strip()]
            for hop in reversed(hops):
                try:
                    hop_addr = ipaddress.ip_address(hop)
                except ValueError:
                    # Fail closed on malformed hop rather than skipping left to a spoofed entry
                    return canonical_peer
                if _is_trusted_ip(hop_addr, trusted_networks):
                    continue
                return str(_normalize_ip(hop_addr))

        real_ip = request.headers.get("x-real-ip")
        if real_ip and real_ip.strip():
            try:
                return str(_normalize_ip(ipaddress.ip_address(real_ip.strip())))
            except ValueError:
                pass

        return canonical_peer

    def check_rate_limit(self, request: Request, client_key: Optional[str] = None) -> None:
        """Evaluate client request timestamp window and raise HTTP 429 if exceeded."""
        key = client_key or self.resolve_client_ip(request)
        now = time.time()

        with self._lock:
            # Retain only timestamps within the current sliding window
            timestamps = [ts for ts in self._records[key] if now - ts < self.window_seconds]
            if len(timestamps) >= self.requests_per_minute:
                retry_after = int(self.window_seconds - (now - timestamps[0])) + 1
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Too many authentication requests. Please try again later.",
                    headers={"Retry-After": str(max(1, retry_after))}
                )
            timestamps.append(now)
            self._records[key] = timestamps

    def reset(self) -> None:
        """Reset internal records (for test isolation)."""
        with self._lock:
            self._records.clear()

# Global rate limiters (10 requests/minute per client IP for auth abuse mitigation)
login_rate_limiter = InMemoryRateLimiter(requests_per_minute=10, window_seconds=60)
register_rate_limiter = InMemoryRateLimiter(requests_per_minute=10, window_seconds=60)
forgot_password_rate_limiter = InMemoryRateLimiter(requests_per_minute=5, window_seconds=900)
recovery_confirm_rate_limiter = InMemoryRateLimiter(requests_per_minute=10, window_seconds=900)

