from typing import Optional
from datetime import datetime
from pydantic import BaseModel, Field, field_validator, model_validator

from app.core.constants import (
    ALLOWED_MODELS_BY_PROVIDER,
    MAX_MODEL_NAME_LENGTH,
    MAX_MODEL_PROVIDER_LENGTH,
    PROVIDER_ALIASES,
)

_ALL_ALLOWED_MODELS = frozenset().union(*ALLOWED_MODELS_BY_PROVIDER.values())


class CreateThreadRequest(BaseModel):
    title: Optional[str] = "New Conversation"

class UpdateThreadRequest(BaseModel):
    title: str

class ChatQueryRequest(BaseModel):
    """User chat request payload."""
    thread_id: Optional[str] = Field(default=None, description="Conversation thread ID")
    document_id: Optional[int] = Field(default=None, description="Target document ID")
    question: str = Field(..., min_length=1, max_length=4000, description="User query")
    model_provider: Optional[str] = Field(
        default=None,
        max_length=MAX_MODEL_PROVIDER_LENGTH,
        description="Provider: anthropic, openai, gemini",
    )
    model_name: Optional[str] = Field(
        default=None,
        max_length=MAX_MODEL_NAME_LENGTH,
        description="Model identifier",
    )

    @field_validator("model_provider", mode="before")
    @classmethod
    def _validate_model_provider(cls, value):
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("model_provider must be a string.")
        cleaned = value.strip().lower()
        if not cleaned:
            return None
        if len(cleaned) > MAX_MODEL_PROVIDER_LENGTH:
            raise ValueError("model_provider exceeds maximum allowed length.")
        canonical = PROVIDER_ALIASES.get(cleaned)
        if canonical is None:
            raise ValueError("Unsupported model provider.")
        return canonical

    @field_validator("model_name", mode="before")
    @classmethod
    def _validate_model_name(cls, value):
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("model_name must be a string.")
        cleaned = value.strip()
        if not cleaned:
            return None
        if len(cleaned) > MAX_MODEL_NAME_LENGTH:
            raise ValueError("model_name exceeds maximum allowed length.")
        if cleaned not in _ALL_ALLOWED_MODELS:
            raise ValueError("Unsupported model name.")
        return cleaned

    @model_validator(mode="after")
    def _validate_provider_model_pair(self):
        if self.model_provider and self.model_name:
            allowed_for_provider = ALLOWED_MODELS_BY_PROVIDER.get(self.model_provider, frozenset())
            if self.model_name not in allowed_for_provider:
                raise ValueError("Requested model name is not supported for the specified provider.")
        return self

class ChatMessageResponse(BaseModel):
    id: int
    thread_id: Optional[str] = None
    document_id: Optional[int] = None
    document_name: Optional[str] = None
    question: str
    answer: str
    model_used: Optional[str] = None
    created_at: datetime

class ThreadResponse(BaseModel):
    id: str
    title: str
    created_at: datetime
    updated_at: datetime
    message_count: Optional[int] = 0
