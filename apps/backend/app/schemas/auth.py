from typing import Optional
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


def normalize_email(email: str) -> str:
    """Trim surrounding whitespace and lowercase an email address consistently."""
    return email.strip().lower() if isinstance(email, str) else email


class UserRegisterSchema(BaseModel):
    full_name: str = Field(..., min_length=1, max_length=100, description="User full name")
    email: EmailStr
    password: str = Field(..., min_length=8, max_length=128, description="User password (min 8 chars)")
    phone_number: Optional[str] = None

    @field_validator("full_name", mode="before")
    @classmethod
    def _normalize_full_name(cls, value):
        if isinstance(value, str):
            trimmed = value.strip()
            if not trimmed:
                raise ValueError("Full name cannot be empty or whitespace only")
            return trimmed
        return value

    @field_validator("email", mode="before")
    @classmethod
    def _normalize_email(cls, value):
        return normalize_email(value)


class UserLoginSchema(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=1, max_length=128, description="User password")

    @field_validator("email", mode="before")
    @classmethod
    def _normalize_email(cls, value):
        return normalize_email(value)


class TokenSchema(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: dict


class UserResponseSchema(BaseModel):
    id: int
    full_name: str
    email: str
    phone_number: Optional[str] = None


class ForgotPasswordSchema(BaseModel):
    email: EmailStr

    @field_validator("email", mode="before")
    @classmethod
    def _normalize_email(cls, value):
        return normalize_email(value)


class ResetPasswordSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(..., min_length=16, max_length=256, description="Email recovery token")
    new_password: str = Field(
        ..., min_length=8, max_length=128, description="New password (8-128 chars)"
    )


class RecoverGoogleSchema(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    token: str = Field(..., min_length=16, max_length=256, description="Email recovery token")
    id_token: str = Field(..., min_length=1, description="Google-issued OAuth2 ID token")


class GoogleLoginSchema(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id_token: str = Field(..., min_length=1, description="Google-issued OAuth2 ID token")
