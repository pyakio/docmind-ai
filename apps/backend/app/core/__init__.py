"""Core configuration, security, logging, constants, and exceptions for DocMind AI."""

from app.core.config import settings, validate_secret_key_configuration
from app.core.security import (
    verify_password,
    get_password_hash,
    create_access_token,
    InMemoryRateLimiter,
    login_rate_limiter,
    register_rate_limiter,
)
from app.core.logging import get_logger, logger
from app.core.constants import (
    DOCUMENT_STATUS_PROCESSING,
    DOCUMENT_STATUS_READY,
    DOCUMENT_STATUS_FAILED,
    ALL_DOCUMENT_STATUSES,
    TOKEN_TYPE_BEARER,
    PROVIDER_ANTHROPIC,
    PROVIDER_OPENAI,
    PROVIDER_GEMINI,
    SUPPORTED_PROVIDERS,
)
from app.core.exceptions import (
    DocMindException,
    EntityNotFoundError,
    DocumentNotFoundError,
    ThreadNotFoundError,
    AuthenticationError,
    RateLimitExceededError,
    IngestionError,
    ProviderError,
)

__all__ = [
    "settings",
    "validate_secret_key_configuration",
    "verify_password",
    "get_password_hash",
    "create_access_token",
    "InMemoryRateLimiter",
    "login_rate_limiter",
    "register_rate_limiter",
    "get_logger",
    "logger",
    "DOCUMENT_STATUS_PROCESSING",
    "DOCUMENT_STATUS_READY",
    "DOCUMENT_STATUS_FAILED",
    "ALL_DOCUMENT_STATUSES",
    "TOKEN_TYPE_BEARER",
    "PROVIDER_ANTHROPIC",
    "PROVIDER_OPENAI",
    "PROVIDER_GEMINI",
    "SUPPORTED_PROVIDERS",
    "DocMindException",
    "EntityNotFoundError",
    "DocumentNotFoundError",
    "ThreadNotFoundError",
    "AuthenticationError",
    "RateLimitExceededError",
    "IngestionError",
    "ProviderError",
]
