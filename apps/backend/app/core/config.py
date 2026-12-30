import ipaddress
import os
from pathlib import Path
from typing import List
from urllib.parse import urlparse
from pydantic_settings import BaseSettings, SettingsConfigDict

# Base directory hierarchy
BACKEND_DIR = Path(__file__).resolve().parent.parent.parent  # apps/backend
PROJECT_ROOT = BACKEND_DIR.parent.parent  # docmind-ai root

def _resolve_default_data_dir() -> Path:
    """Resolve data directory prioritizing shared root data/ with fallback to backend local data/."""
    root_data = PROJECT_ROOT / "data"
    backend_data = BACKEND_DIR / "data"
    if root_data.exists():
        return root_data
    if backend_data.exists():
        return backend_data
    root_data.mkdir(parents=True, exist_ok=True)
    return root_data

DEFAULT_DATA_DIR = _resolve_default_data_dir()

class Settings(BaseSettings):
    PROJECT_NAME: str = "DocMind AI Backend"
    API_V1_STR: str = "/api/v1"
    ENVIRONMENT: str = os.getenv("ENVIRONMENT", "development")
    INSECURE_FALLBACK_SECRET: str = "docmind-super-secure-jwt-secret-key-prod-2026"
    SECRET_KEY: str = ""
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24  # 24 Hours
    ALGORITHM: str = "HS256"
    GOOGLE_CLIENT_ID: str = ""
    ALLOWED_ORIGINS: List[str] = [
        "http://localhost:5173",
        "http://localhost:3000",
        "http://127.0.0.1:5173",
        "http://localhost:8000",
    ]

    # Account Recovery & Email Delivery Settings (credentials supplied via env only)
    EMAIL_PROVIDER: str = "disabled"  # "smtp", "resend", "console" (dev only), or "disabled"
    EMAIL_FROM_ADDRESS: str = ""
    EMAIL_FROM_NAME: str = "DocMind AI"
    FRONTEND_BASE_URL: str = "http://localhost:5173"
    RECOVERY_TOKEN_EXPIRE_MINUTES: int = 30
    RECOVERY_EMAIL_COOLDOWN_SECONDS: int = 60
    RECOVERY_EMAIL_HOURLY_LIMIT: int = 3
    DEV_LOG_RECOVERY_LINKS: bool = False
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_USE_TLS: bool = True
    SMTP_USE_SSL: bool = False
    SMTP_TIMEOUT_SECONDS: int = 10
    RESEND_API_KEY: str = ""

    # Reverse Proxy & Network Security Settings
    # When False (default): client IP is derived strictly from TCP socket peer (request.client.host).
    # When True: forwarding headers are trusted ONLY when the direct TCP peer is listed in TRUSTED_PROXY_IPS.
    TRUST_PROXY_HEADERS: bool = os.getenv("TRUST_PROXY_HEADERS", "false").lower() in ("true", "1", "yes")
    TRUSTED_PROXY_IPS: str = os.getenv("TRUSTED_PROXY_IPS", "")

    # Database
    DATABASE_URL: str = os.getenv("DATABASE_URL", f"sqlite:///{DEFAULT_DATA_DIR}/docmind.db")

    # Vector DB
    CHROMADB_DIR: str = os.getenv("CHROMADB_DIR", str(DEFAULT_DATA_DIR / "chromadb"))

    # Uploads Storage
    UPLOAD_DIR: str = os.getenv("UPLOAD_DIR", str(DEFAULT_DATA_DIR / "uploads"))

    # LLM & Embedding API Keys
    ANTHROPIC_API_KEY: str = os.getenv("ANTHROPIC_API_KEY", "")
    OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "")
    GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "")
    OLLAMA_BASE_URL: str = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")

    # Document Chunking Settings
    CHUNK_SIZE: int = 1200
    CHUNK_OVERLAP: int = 200

    # RAG Retrieval & Context Compression Settings
    RAG_DEFAULT_TOP_K: int = 6
    RAG_SUMMARY_TOP_K: int = 8
    RAG_MAX_CONTEXT_TOKENS: int = 6000
    RAG_MAX_CONTEXT_CHARS: int = 24000

    # LLM Generation & Routing Settings
    DEFAULT_EMBEDDING_MODEL: str = "text-embedding-3-large"
    DEFAULT_LLM_PROVIDER: str = "anthropic"
    DEFAULT_ANTHROPIC_MODEL: str = "claude-3-5-sonnet-20241022"
    DEFAULT_GEMINI_MODEL: str = "gemini-1.5-flash"
    DEFAULT_OPENAI_MODEL: str = "gpt-4o"
    LLM_TEMPERATURE: float = 0.3
    LLM_MAX_TOKENS: int = 2048
    LLM_MAX_RETRIES: int = 2
    LLM_RETRY_DELAY: float = 1.0

    # Embedding Settings
    EMBEDDING_DIMENSION: int = 3072
    EMBEDDING_BATCH_SIZE: int = 64

    # Document Upload & Storage Settings
    ALLOWED_EXTENSIONS: List[str] = [
        ".pdf", ".docx", ".doc", ".txt", ".md", ".png", ".jpg", ".jpeg", ".webp"
    ]
    MAX_UPLOAD_SIZE_BYTES: int = 50 * 1024 * 1024  # 50 MB
    MAX_UPLOAD_MULTIPART_OVERHEAD_BYTES: int = 1 * 1024 * 1024  # 1 MB boundary/metadata allowance

    # Document Parsing & Expansion Safety Limits (CWE-409 / CWE-1333)
    MAX_DOCX_ENTRIES: int = 1000
    MAX_DOCX_ENTRY_BYTES: int = 25 * 1024 * 1024  # 25 MB uncompressed per entry
    MAX_DOCX_TOTAL_BYTES: int = 100 * 1024 * 1024  # 100 MB total uncompressed
    MAX_DOCX_COMPRESSION_RATIO: int = 100  # applied when entry expanded > ratio min threshold
    MAX_DOCX_RATIO_MIN_BYTES: int = 1 * 1024 * 1024  # 1 MB threshold for ratio check
    MAX_TEXT_PARSE_CHARS: int = 5_000_000  # 5M chars cap for TXT/MD parsing

    model_config = SettingsConfigDict(
        env_file=(".env", str(PROJECT_ROOT / ".env"), str(BACKEND_DIR / ".env")),
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore"
    )

settings = Settings()

MIN_SECRET_KEY_LENGTH = 32
_DISALLOWED_SECRET_KEYS = frozenset({
    "docmind-super-secure-jwt-secret-key-prod-2026",
    "replace-this-with-a-super-secret-key-change-in-production",
    "changeme",
    "change-me",
    "your-secret-key",
    "secret",
})


def parse_trusted_proxy_networks(raw_value: str) -> list:
    """Parse comma-separated trusted proxy IPv4/IPv6 addresses or CIDRs safely.

    Rejects malformed entries and wildcard CIDRs (prefixlen == 0, such as
    0.0.0.0/0 or ::/0) by raising ValueError.
    """
    networks = []
    for item in (raw_value or "").split(","):
        candidate = item.strip()
        if not candidate:
            continue
        network = ipaddress.ip_network(candidate, strict=False)
        if network.prefixlen == 0:
            raise ValueError(
                "Wildcard CIDR ranges (0.0.0.0/0 or ::/0) are not permitted in TRUSTED_PROXY_IPS."
            )
        networks.append(network)
    return networks


def validate_trusted_proxy_configuration(settings_obj: Settings = settings) -> None:
    """Fail fast at startup when TRUST_PROXY_HEADERS=true with missing or invalid TRUSTED_PROXY_IPS.

    Leaves startup behavior unchanged when TRUST_PROXY_HEADERS is disabled (default).
    Never echoes raw configuration values in error messages.
    """
    if not settings_obj.TRUST_PROXY_HEADERS:
        return

    try:
        networks = parse_trusted_proxy_networks(settings_obj.TRUSTED_PROXY_IPS)
    except ValueError:
        raise RuntimeError(
            "FATAL: Invalid TRUSTED_PROXY_IPS configuration while TRUST_PROXY_HEADERS=true. "
            "Specify valid, non-wildcard comma-separated IPv4/IPv6 addresses or CIDRs."
        ) from None

    if not networks:
        raise RuntimeError(
            "FATAL: TRUST_PROXY_HEADERS=true requires TRUSTED_PROXY_IPS to contain at least "
            "one explicit trusted proxy IP address or CIDR range."
        )


def validate_secret_key_configuration(settings_obj: Settings = settings) -> None:
    """Validate that SECRET_KEY is explicitly configured and strong in every environment.

    Raises:
        RuntimeError: If SECRET_KEY is unset, empty, shorter than 32 characters,
                      or matches a known placeholder/fallback value. Never logs the key.
    """
    secret = (settings_obj.SECRET_KEY or "").strip()
    env_label = (settings_obj.ENVIRONMENT or "unknown").strip().lower() or "unknown"

    if not secret:
        raise RuntimeError(
            f"FATAL: Missing or empty SECRET_KEY (environment='{env_label}'). "
            "Generate a strong key with `python3 -c \"import secrets; print(secrets.token_urlsafe(32))\"` "
            "and configure SECRET_KEY via environment variable or .env file."
        )

    if (
        secret == settings_obj.INSECURE_FALLBACK_SECRET
        or secret.lower() in _DISALLOWED_SECRET_KEYS
    ):
        raise RuntimeError(
            f"FATAL: Insecure placeholder SECRET_KEY configured (environment='{env_label}'). "
            "Replace it with a unique key generated via `python3 -c \"import secrets; print(secrets.token_urlsafe(32))\"`."
        )

    if len(secret) < MIN_SECRET_KEY_LENGTH:
        raise RuntimeError(
            f"FATAL: SECRET_KEY must be at least {MIN_SECRET_KEY_LENGTH} characters long (environment='{env_label}'). "
            "Generate a strong key with `python3 -c \"import secrets; print(secrets.token_urlsafe(32))\"`."
        )


_LOCAL_SMTP_HOSTS = frozenset({"localhost", "mailpit", "mailhog"})
LOCAL_DEV_ENVIRONMENTS = frozenset({"development", "dev", "local"})


def is_local_dev_environment(settings_obj: Settings = settings) -> bool:
    """Return True only for explicit local development environments."""
    return (settings_obj.ENVIRONMENT or "").strip().lower() in LOCAL_DEV_ENVIRONMENTS


def is_local_smtp_host(host: str) -> bool:
    """Return True only for explicitly local development SMTP hosts/loopback IPs."""
    normalized = (host or "").strip().lower()
    if normalized.startswith("[") and normalized.endswith("]"):
        normalized = normalized[1:-1]
    if not normalized:
        return False
    if normalized in _LOCAL_SMTP_HOSTS:
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def validate_frontend_base_url(settings_obj: Settings = settings) -> None:
    """Validate FRONTEND_BASE_URL structurally and enforce scheme policy per environment.

    - Local development (development/dev/local): permits http:// and https:// origins.
    - Non-local environments (staging/qa/production/prod/etc.): requires https:// only.
    - Rejects missing/invalid hostnames, malformed/out-of-range ports, embedded credentials,
      query/fragment/params, backslashes, and whitespace/control characters without silently
      rewriting the URL or echoing credentials.
    """
    raw_value = settings_obj.FRONTEND_BASE_URL or ""
    candidate = raw_value.strip()
    is_local_dev = is_local_dev_environment(settings_obj)

    if not candidate:
        raise RuntimeError("FATAL: FRONTEND_BASE_URL must be configured.")
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F or ch == "\\" for ch in candidate):
        raise RuntimeError("FATAL: FRONTEND_BASE_URL contains invalid whitespace or control characters.")

    try:
        parsed = urlparse(candidate)
    except ValueError:
        raise RuntimeError("FATAL: FRONTEND_BASE_URL is not a valid URL.") from None

    scheme = (parsed.scheme or "").lower()
    allowed_schemes = ("http", "https") if is_local_dev else ("https",)
    if scheme not in allowed_schemes:
        if not is_local_dev:
            raise RuntimeError(
                "FATAL: FRONTEND_BASE_URL must use https:// outside local development."
            )
        raise RuntimeError("FATAL: FRONTEND_BASE_URL must use http:// or https://.")

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise RuntimeError("FATAL: FRONTEND_BASE_URL must not contain embedded credentials.")

    if "?" in candidate or "#" in candidate or parsed.params or parsed.query or parsed.fragment:
        raise RuntimeError(
            "FATAL: FRONTEND_BASE_URL must not contain URL parameters, query strings, or fragments."
        )

    hostname = parsed.hostname
    if not hostname:
        raise RuntimeError("FATAL: FRONTEND_BASE_URL must include a valid hostname.")
    if hostname.startswith(".") or hostname.endswith(".") or ".." in hostname:
        raise RuntimeError("FATAL: FRONTEND_BASE_URL contains an invalid hostname.")
    if "%" in hostname:
        raise RuntimeError("FATAL: FRONTEND_BASE_URL hostname must not contain percent-encoded characters.")
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        # Not an IP literal; verify hostname labels contain only standard DNS characters
        labels = hostname.split(".")
        if not all(
            label
            and len(label) <= 63
            and not label.startswith("-")
            and not label.endswith("-")
            and all(ch.isalnum() or ch == "-" for ch in label)
            for label in labels
        ):
            raise RuntimeError("FATAL: FRONTEND_BASE_URL contains an invalid hostname.") from None

    try:
        port = parsed.port
    except ValueError:
        raise RuntimeError("FATAL: FRONTEND_BASE_URL contains an invalid port.") from None
    if port is not None and not (1 <= port <= 65535):
        raise RuntimeError("FATAL: FRONTEND_BASE_URL port must be between 1 and 65535.")


def validate_email_configuration(settings_obj: Settings = settings) -> None:
    """Fail fast if recovery email delivery or frontend base URL is invalid/insecure."""
    is_prod = (settings_obj.ENVIRONMENT or "").strip().lower() in ("production", "prod")
    is_local_dev = is_local_dev_environment(settings_obj)
    provider = (settings_obj.EMAIL_PROVIDER or "").strip().lower()
    if provider not in ("smtp", "resend", "console", "disabled"):
        raise RuntimeError(
            "FATAL: Invalid EMAIL_PROVIDER. Supported values: smtp, resend, console, disabled."
        )

    # Validate FRONTEND_BASE_URL structurally in all environments (requires https:// outside local dev)
    validate_frontend_base_url(settings_obj)

    # Restrict console recovery provider and dev recovery link output strictly to local dev
    if not is_local_dev:
        if provider == "console":
            raise RuntimeError(
                "FATAL: EMAIL_PROVIDER='console' is permitted only in local development "
                "(ENVIRONMENT=development/dev/local)."
            )
        if settings_obj.DEV_LOG_RECOVERY_LINKS:
            raise RuntimeError(
                "FATAL: DEV_LOG_RECOVERY_LINKS must be false outside local development "
                "(ENVIRONMENT=development/dev/local)."
            )

    # Enforce TLS/SSL for remote SMTP hosts in ALL environments (prevents CWE-319)
    if provider == "smtp" and not (settings_obj.SMTP_USE_TLS or settings_obj.SMTP_USE_SSL):
        smtp_host = (settings_obj.SMTP_HOST or "").strip()
        if smtp_host and not is_local_smtp_host(smtp_host):
            raise RuntimeError(
                "FATAL: SMTP_USE_TLS or SMTP_USE_SSL must be enabled for non-local SMTP hosts."
            )

    if not is_prod:
        return

    if provider in ("disabled", "console"):
        raise RuntimeError(
            "FATAL: Production requires EMAIL_PROVIDER to be 'smtp' or 'resend'. "
            "Disabled and console email providers are not permitted in production."
        )
    if settings_obj.DEV_LOG_RECOVERY_LINKS:
        raise RuntimeError(
            "FATAL: DEV_LOG_RECOVERY_LINKS must be false in production."
        )
    if not (settings_obj.EMAIL_FROM_ADDRESS or "").strip():
        raise RuntimeError(
            "FATAL: EMAIL_FROM_ADDRESS must be configured in production."
        )
    if provider == "smtp":
        if not (settings_obj.SMTP_HOST or "").strip():
            raise RuntimeError("FATAL: SMTP_HOST must be configured in production when EMAIL_PROVIDER=smtp.")
        if not (settings_obj.SMTP_USE_TLS or settings_obj.SMTP_USE_SSL):
            raise RuntimeError("FATAL: SMTP_USE_TLS or SMTP_USE_SSL must be enabled in production.")
    elif provider == "resend":
        if not (settings_obj.RESEND_API_KEY or "").strip():
            raise RuntimeError("FATAL: RESEND_API_KEY must be configured in production when EMAIL_PROVIDER=resend.")


def validate_recovery_channel_for_migration(settings_obj: Settings = settings) -> None:
    """Verify a deliverable recovery channel exists before flagging legacy accounts.

    Prevents the Wave 2 password_reset_required migration from locking out existing
    accounts when no working recovery path is configured (e.g., EMAIL_PROVIDER=disabled
    or console mode without DEV_LOG_RECOVERY_LINKS=true). Production never allows console.
    """
    validate_email_configuration(settings_obj)

    is_prod = (settings_obj.ENVIRONMENT or "").strip().lower() in ("production", "prod")
    provider = (settings_obj.EMAIL_PROVIDER or "").strip().lower()

    if provider == "disabled":
        raise RuntimeError(
            "FATAL: Refusing to run password_reset_required migration on existing accounts "
            "while EMAIL_PROVIDER='disabled'. Configure EMAIL_PROVIDER='smtp' or 'resend' "
            "(or in development only, EMAIL_PROVIDER='console' with DEV_LOG_RECOVERY_LINKS=true) "
            "so existing users can recover access."
        )

    if provider == "console":
        if is_prod or not settings_obj.DEV_LOG_RECOVERY_LINKS:
            raise RuntimeError(
                "FATAL: Refusing to run password_reset_required migration with "
                "EMAIL_PROVIDER='console' unless running in development with "
                "DEV_LOG_RECOVERY_LINKS=true."
            )
        return

    if not (settings_obj.EMAIL_FROM_ADDRESS or "").strip():
        raise RuntimeError(
            "FATAL: Refusing to run password_reset_required migration without "
            "EMAIL_FROM_ADDRESS configured."
        )
    if provider == "smtp":
        smtp_host = (settings_obj.SMTP_HOST or "").strip()
        if not smtp_host:
            raise RuntimeError(
                "FATAL: Refusing to run password_reset_required migration without "
                "SMTP_HOST configured."
            )
        if not (settings_obj.SMTP_USE_TLS or settings_obj.SMTP_USE_SSL) and (
            is_prod or not is_local_smtp_host(smtp_host)
        ):
            raise RuntimeError(
                "FATAL: Refusing to run password_reset_required migration with plaintext "
                "remote SMTP. Enable SMTP_USE_TLS or SMTP_USE_SSL."
            )
    elif provider == "resend":
        if not (settings_obj.RESEND_API_KEY or "").strip():
            raise RuntimeError(
                "FATAL: Refusing to run password_reset_required migration without "
                "RESEND_API_KEY configured."
            )

