"""Authentication and user management domain service."""

import secrets
from typing import Optional
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.db.models import User
from app.core.security import (
    create_access_token,
    get_password_hash,
    verify_and_update_password,
)
from app.schemas.auth import UserRegisterSchema, UserLoginSchema, normalize_email


class AuthService:
    """Encapsulates user registration, credential authentication, and token generation."""

    @staticmethod
    def build_token_response(user: User, access_token: str) -> dict:
        """Construct standard token response dictionary."""
        return {
            "access_token": access_token,
            "token_type": "bearer",
            "user": {
                "id": user.id,
                "full_name": user.full_name,
                "email": user.email,
                "phone_number": user.phone_number,
            },
        }

    @staticmethod
    def get_user_by_email(db: Session, email: str) -> Optional[User]:
        """Fetch user by normalized email address (trimmed and lowercased)."""
        email_norm = normalize_email(email)
        return db.query(User).filter(func.lower(func.trim(User.email)) == email_norm).first()

    @staticmethod
    def get_user_by_id(db: Session, user_id: int) -> Optional[User]:
        """Fetch user by primary key ID."""
        return db.query(User).filter(User.id == user_id).first()

    @classmethod
    def register_user(cls, db: Session, user_in: UserRegisterSchema) -> tuple[Optional[User], Optional[str]]:
        """Register a new user if not already existing.
        
        Returns:
            (User, None) on success.
            (None, error_message) on conflict.
        """
        email_norm = normalize_email(user_in.email)
        existing = cls.get_user_by_email(db, email_norm)
        if existing:
            return None, "User with this email already exists"

        hashed_pwd = get_password_hash(user_in.password)
        new_user = User(
            full_name=user_in.full_name.strip(),
            email=email_norm,
            phone_number=user_in.phone_number,
            hashed_password=hashed_pwd,
            password_reset_required=False,
            token_version=0,
        )
        db.add(new_user)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return None, "User with this email already exists"
        db.refresh(new_user)
        return new_user, None

    @classmethod
    def authenticate_user_with_status(
        cls, db: Session, login_data: UserLoginSchema
    ) -> tuple[Optional[User], Optional[str]]:
        """Authenticate user by full password verification and transparent hash upgrade.

        Returns:
            (User, None) on success.
            (None, 'password_reset_required') if credentials matched a legacy flagged account.
            (None, 'invalid_credentials') otherwise.
        """
        user = cls.get_user_by_email(db, login_data.email)
        if not user:
            return None, "invalid_credentials"

        verified_hash = user.hashed_password
        verified_token_version = int(user.token_version or 0)
        verified, new_hash = verify_and_update_password(
            login_data.password, verified_hash
        )
        if not verified:
            return None, "invalid_credentials"

        if user.is_active is not True:
            return None, "invalid_credentials"

        if user.password_reset_required:
            return None, "password_reset_required"

        if new_hash:
            user_id = user.id
            # Atomic conditional update prevents overwriting a concurrent password reset
            updated = (
                db.query(User)
                .filter(
                    User.id == user_id,
                    User.hashed_password == verified_hash,
                    User.is_active.is_(True),
                    User.password_reset_required.is_(False),
                    User.token_version == verified_token_version,
                )
                .update(
                    {User.hashed_password: new_hash},
                    synchronize_session=False,
                )
            )
            if updated != 1:
                db.rollback()
                # Another concurrent login may have already upgraded the same legacy hash
                # without bumping token_version. Reload and re-verify against the latest hash.
                reloaded = db.query(User).filter(User.id == user_id).first()
                if (
                    reloaded is None
                    or reloaded.is_active is not True
                    or reloaded.password_reset_required
                    or int(reloaded.token_version or 0) != verified_token_version
                ):
                    return None, "invalid_credentials"
                reverified, _ = verify_and_update_password(
                    login_data.password, reloaded.hashed_password
                )
                if not reverified:
                    return None, "invalid_credentials"
                return reloaded, None
            db.commit()
            # Ensure a password reset committing between commit and refresh cannot
            # grant this login the reset's incremented token_version.
            db.refresh(user)
            if user.is_active is not True or int(user.token_version or 0) != verified_token_version:
                return None, "invalid_credentials"
        else:
            # Re-verify current DB state so a concurrent password reset or deactivation cannot be bypassed
            current = (
                db.query(
                    User.hashed_password,
                    User.is_active,
                    User.password_reset_required,
                    User.token_version,
                )
                .filter(User.id == user.id)
                .first()
            )
            if (
                current is None
                or current.hashed_password != verified_hash
                or current.is_active is not True
                or current.password_reset_required
                or int(current.token_version or 0) != verified_token_version
            ):
                return None, "invalid_credentials"

        return user, None

    @classmethod
    def authenticate_user(cls, db: Session, login_data: UserLoginSchema) -> Optional[User]:
        """Authenticate user by email and password verification.

        Returns:
            User on valid non-reset-required credentials, None otherwise.
        """
        user, _ = cls.authenticate_user_with_status(db, login_data)
        return user

    @staticmethod
    def get_user_by_google_sub(db: Session, google_sub: str) -> Optional[User]:
        """Fetch user by stable Google subject identifier."""
        return db.query(User).filter(User.google_sub == google_sub).first()

    @classmethod
    def google_authenticate(
        cls,
        db: Session,
        verified_claims: dict,
    ) -> tuple[Optional[User], Optional[str]]:
        """Find or create a user strictly from verified Google ID-token claims.

        Uses Google's stable `sub` claim as primary identity. Does not silently
        link a Google account onto an existing local or differently linked account.
        """
        google_sub = verified_claims["sub"]
        verified_email = normalize_email(verified_claims["email"])
        verified_name = verified_claims.get("name") or "Google User"

        user = cls.get_user_by_google_sub(db, google_sub)
        if user:
            if user.is_active is not True:
                return None, "inactive_account"
            return user, None

        existing_by_email = (
            db.query(User)
            .filter(func.lower(func.trim(User.email)) == verified_email)
            .first()
        )
        if existing_by_email:
            # Do not auto-link or backfill google_sub by email alone: legacy accounts
            # created before ID-token verification lack proven ownership, and automatic
            # linking onto local accounts risks pre-account takeover. Recovery requires
            # an email-verified reset/link flow (not yet available while forgot-password
            # is a stub without SMTP/email infrastructure).
            return (
                None,
                "An account with this email already exists and cannot be linked automatically.",
            )

        random_secret = secrets.token_urlsafe(32)
        hashed_pwd = get_password_hash(random_secret)
        user = User(
            full_name=verified_name,
            email=verified_email,
            google_sub=google_sub,
            hashed_password=hashed_pwd,
            password_reset_required=False,
        )
        db.add(user)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            existing = cls.get_user_by_google_sub(db, google_sub)
            if existing:
                if existing.is_active is not True:
                    return None, "inactive_account"
                return existing, None
            return (
                None,
                "An account with this email already exists and cannot be linked automatically.",
            )
        db.refresh(user)
        return user, None

    @staticmethod
    def create_user_token(user: User) -> str:
        """Generate JWT access token carrying the user's current revocation version."""
        return create_access_token(
            subject=user.id,
            token_version=int(user.token_version or 0),
        )


auth_service = AuthService()
