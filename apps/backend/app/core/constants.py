"""DocMind AI application constants."""

# Document Ingestion Statuses
DOCUMENT_STATUS_PROCESSING = "processing"
DOCUMENT_STATUS_READY = "ready"
DOCUMENT_STATUS_FAILED = "failed"
DOCUMENT_STATUS_DELETING = "deleting"

ALL_DOCUMENT_STATUSES = [
    DOCUMENT_STATUS_PROCESSING,
    DOCUMENT_STATUS_READY,
    DOCUMENT_STATUS_FAILED,
    DOCUMENT_STATUS_DELETING,
]

# Authentication Constants
TOKEN_TYPE_BEARER = "bearer"

# LLM Providers
PROVIDER_ANTHROPIC = "anthropic"
PROVIDER_OPENAI = "openai"
PROVIDER_GEMINI = "gemini"

SUPPORTED_PROVIDERS = [
    PROVIDER_ANTHROPIC,
    PROVIDER_OPENAI,
    PROVIDER_GEMINI,
]

PROVIDER_ALIASES = {
    PROVIDER_ANTHROPIC: PROVIDER_ANTHROPIC,
    "claude": PROVIDER_ANTHROPIC,
    PROVIDER_OPENAI: PROVIDER_OPENAI,
    "chatgpt": PROVIDER_OPENAI,
    PROVIDER_GEMINI: PROVIDER_GEMINI,
    "google": PROVIDER_GEMINI,
}

PROVIDER_DEFAULT_MODELS = {
    PROVIDER_ANTHROPIC: "claude-sonnet-5",
    PROVIDER_OPENAI: "gpt-5.6-terra",
    PROVIDER_GEMINI: "gemini-3.6-flash",
}

ALLOWED_MODELS_BY_PROVIDER = {
    PROVIDER_ANTHROPIC: frozenset({
        "claude-sonnet-5",
        "claude-opus-5",
        "claude-haiku-4-5",
        "claude-3-7-sonnet",
        "claude-3-5-sonnet",
        "claude-3-opus",
        "claude-3-haiku",
    }),
    PROVIDER_OPENAI: frozenset({
        "gpt-5.6-terra",
        "gpt-5.6-sol",
        "gpt-5.6-luna",
        "gpt-4o",
        "gpt-4o-mini",
    }),
    PROVIDER_GEMINI: frozenset({
        "gemini-3.6-flash",
        "gemini-3.1-pro-preview",
        "gemini-3.5-flash-lite",
        "gemini-1.5-flash",
        "gemini-1.5-pro",
        "gemini-2.0-flash",
    }),
}

MAX_MODEL_PROVIDER_LENGTH = 32
MAX_MODEL_NAME_LENGTH = 64
