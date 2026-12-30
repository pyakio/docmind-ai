"""Account recovery domain service for email-verified password resets and legacy Google linking."""

import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logging import get_logger
from app.core.security import get_password_hash
from app.db.models import PasswordResetToken, User
from app.db.session import SessionLocal, find_user_by_normalized_email
from app.schemas.auth import normalize_email
from app.services.email_service import EmailDeliveryError, email_service

logger = get_logger(__name__)

INVALID_TOKEN_MESSAGE = "Invalid or expired recovery token."
GENERIC_FORGOT_PASSWORD_MESSAGE = (
    "If an account exists for this email address, recovery instructions have been sent."
)


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def hash_recovery_token(raw_token: str) -> str:
    """Return SHA-256 hex digest of a recovery token (raw tokens are never persisted)."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def build_recovery_url(raw_token: str) -> str:
    """Build recovery URL carrying the raw token in the URL fragment."""
    base_url = (settings.FRONTEND_BASE_URL or "").strip().rstrip("/")
    return f"{base_url}/reset-password#token={raw_token}"


def _acquire_sqlite_immediate_tx(db: Session) -> str:
    """Return dialect name and acquire SQLite RESERVED write lock before first read."""
    bind = db.get_bind()
    dialect_name = bind.dialect.name if bind is not None else ""
    if dialect_name == "sqlite":
        # Acquire a RESERVED write lock before the first read so concurrent
        # operations cannot hit deferred read->write upgrade deadlocks.
        # SQLAlchemy's with_for_update() is a no-op on SQLite.
        raw_conn = db.connection().connection.driver_connection
        if raw_conn is not None and not raw_conn.in_transaction:
            raw_conn.execute("BEGIN IMMEDIATE")
    return dialect_name


def _lock_user_for_token(db: Session, token_hash: str, dialect_name: str) -> Optional[User]:
    """Resolve token owner without locking the token row, then lock User row first.

    Matches request_password_reset() lock ordering (User -> PasswordResetToken)
    to prevent PostgreSQL AB/BA deadlocks between concurrent issuance and consumption.
    """
    token_owner_row = (
        db.query(PasswordResetToken.user_id)
        .filter(PasswordResetToken.token_hash == token_hash)
        .first()
    )
    if token_owner_row is None:
        return None

    user_query = db.query(User).filter(User.id == token_owner_row[0])
    if dialect_name == "postgresql":
        user_query = user_query.with_for_update()
    return user_query.first()


def _consume_token_atomic(
    db: Session,
    token_hash: str,
    now: datetime,
    expected_user_id: Optional[int] = None,
) -> Optional[PasswordResetToken]:
    """Atomically mark an unused, uninvalidated, unexpired token as used."""
    filters = [
        PasswordResetToken.token_hash == token_hash,
        PasswordResetToken.used_at.is_(None),
        PasswordResetToken.invalidated_at.is_(None),
        PasswordResetToken.expires_at > now,
    ]
    if expected_user_id is not None:
        filters.append(PasswordResetToken.user_id == expected_user_id)

    consumed = (
        db.query(PasswordResetToken)
        .filter(*filters)
        .update({PasswordResetToken.used_at: now}, synchronize_session=False)
    )
    if consumed != 1:
        db.rollback()
        return None
    return (
        db.query(PasswordResetToken)
        .filter(PasswordResetToken.token_hash == token_hash)
        .first()
    )


def _invalidate_other_tokens_for_user(db: Session, user_id: int, now: datetime) -> None:
    db.query(PasswordResetToken).filter(
        PasswordResetToken.user_id == user_id,
        PasswordResetToken.used_at.is_(None),
        PasswordResetToken.invalidated_at.is_(None),
    ).update({PasswordResetToken.invalidated_at: now}, synchronize_session=False)


class RecoveryService:
    """Handles token issuance, DB-backed rate limits, password resets, and legacy Google linking."""

    @staticmethod
    def request_password_reset(db: Session, email: str) -> None:
        """Issue and email a hashed single-use recovery token when permitted.

        Always returns cleanly without leaking account existence, cooldown state,
        or delivery errors. Never logs raw recovery tokens or URLs.
        """
        email_norm = normalize_email(email)
        if not email_norm:
            return

        committed = False
        try:
            dialect_name = _acquire_sqlite_immediate_tx(db)

            user = find_user_by_normalized_email(
                db,
                email_norm,
                for_update=(dialect_name == "postgresql"),
            )
            if not user:
                return
            if user.is_active is not True:
                return
            # Google-only accounts (linked to Google and not flagged for legacy password reset)
            # must not receive a password-reset path bypassing Google identity policy.
            if user.google_sub is not None and not user.password_reset_required:
                return

            now = _utc_now_naive()
            cooldown_cutoff = now - timedelta(seconds=settings.RECOVERY_EMAIL_COOLDOWN_SECONDS)
            hourly_cutoff = now - timedelta(hours=1)

            recent_in_cooldown = (
                db.query(PasswordResetToken.id)
                .filter(
                    PasswordResetToken.email == email_norm,
                    PasswordResetToken.created_at > cooldown_cutoff,
                )
                .first()
            )
            if recent_in_cooldown is not None:
                return

            hourly_count = (
                db.query(func.count(PasswordResetToken.id))
                .filter(
                    PasswordResetToken.email == email_norm,
                    PasswordResetToken.created_at > hourly_cutoff,
                )
                .scalar()
            )
            if (hourly_count or 0) >= settings.RECOVERY_EMAIL_HOURLY_LIMIT:
                return

            # Invalidate any prior unused tokens for this user before issuing a new one
            _invalidate_other_tokens_for_user(db, user.id, now)

            raw_token = secrets.token_urlsafe(32)
            token_record = PasswordResetToken(
                user_id=user.id,
                email=email_norm,
                token_hash=hash_recovery_token(raw_token),
                expires_at=now + timedelta(minutes=settings.RECOVERY_TOKEN_EXPIRE_MINUTES),
                created_at=now,
            )
            db.add(token_record)
            db.flush()
            token_id = token_record.id
            recipient_email = user.email
            eligible_for_google_recovery = bool(
                user.google_sub is None and user.password_reset_required is True
            )
            db.commit()
            committed = True
        except OperationalError as err:
            db.rollback()
            logger.error(f"[Recovery] Database contention during token issuance ({type(err).__name__}).")
            return
        finally:
            if not committed:
                db.rollback()

        reset_url = build_recovery_url(raw_token)
        try:
            if eligible_for_google_recovery:
                email_service.send_recovery_email(
                    recipient_email, reset_url, include_google_recovery=True
                )
            else:
                email_service.send_recovery_email(recipient_email, reset_url)
        except EmailDeliveryError as err:
            logger.error(f"[Recovery] Email delivery failed (definite={err.definite}): {err}")
            if err.definite:
                db.query(PasswordResetToken).filter(
                    PasswordResetToken.id == token_id,
                    PasswordResetToken.used_at.is_(None),
                ).update({PasswordResetToken.invalidated_at: _utc_now_naive()}, synchronize_session=False)
                db.commit()
        except Exception as err:
            # Unexpected exceptions do not prove rejection; retain token until expiry or use.
            logger.error(f"[Recovery] Unexpected email delivery error ({type(err).__name__}).")

    @staticmethod
    def request_password_reset_in_background(email: str) -> None:
        """Run password-reset issuance and delivery outside the HTTP request cycle.

        Uses its own short-lived DB session so callers can return an identical
        generic HTTP 200 response immediately without leaking account existence
        via email-delivery latency (CWE-208).
        """
        db = SessionLocal()
        try:
            RecoveryService.request_password_reset(db, email)
        except Exception as err:
            db.rollback()
            logger.error(f"[Recovery] Background password-reset error ({type(err).__name__}).")
        finally:
            db.close()

    @staticmethod
    def reset_password_with_token(
        db: Session,
        raw_token: str,
        new_password: str,
    ) -> tuple[bool, Optional[str]]:
        """Atomically consume a recovery token and set a new full-length PBKDF2 password."""
        token_str = (raw_token or "").strip()
        if not token_str:
            return False, INVALID_TOKEN_MESSAGE

        token_hash = hash_recovery_token(token_str)

        dialect_name = _acquire_sqlite_immediate_tx(db)
        user = _lock_user_for_token(db, token_hash, dialect_name)
        if (
            not user
            or user.is_active is not True
            or (user.google_sub is not None and not user.password_reset_required)
        ):
            db.rollback()
            return False, INVALID_TOKEN_MESSAGE

        # Capture timestamp AFTER acquiring the User row lock so expiry is evaluated
        # at consumption time rather than before a potentially long lock wait.
        now = _utc_now_naive()
        token_row = _consume_token_atomic(db, token_hash, now, expected_user_id=user.id)
        if not token_row:
            return False, INVALID_TOKEN_MESSAGE

        if normalize_email(user.email) != token_row.email:
            db.rollback()
            return False, INVALID_TOKEN_MESSAGE

        new_hash = get_password_hash(new_password)
        updated = (
            db.query(User)
            .filter(
                User.id == token_row.user_id,
                User.is_active.is_(True),
                (User.google_sub.is_(None) | User.password_reset_required.is_(True)),
            )
            .update(
                {
                    User.hashed_password: new_hash,
                    User.password_reset_required: False,
                    User.token_version: func.coalesce(User.token_version, 0) + 1,
                },
                synchronize_session=False,
            )
        )
        if updated != 1:
            db.rollback()
            return False, INVALID_TOKEN_MESSAGE
        _invalidate_other_tokens_for_user(db, user.id, now)
        db.commit()
        return True, None

    @staticmethod
    def recover_google_with_token(
        db: Session,
        raw_token: str,
        verified_claims: dict,
    ) -> tuple[bool, Optional[str], str]:
        """Link a verified Google identity to a recovery account using a valid email token.

        Preserves `password_reset_required` unchanged and does NOT issue a JWT.
        """
        token_str = (raw_token or "").strip()
        if not token_str:
            return False, "invalid_token", INVALID_TOKEN_MESSAGE

        token_hash = hash_recovery_token(token_str)

        dialect_name = _acquire_sqlite_immediate_tx(db)
        user = _lock_user_for_token(db, token_hash, dialect_name)
        # Legacy recovery linking is restricted strictly to unlinked accounts requiring reset
        # (google_sub IS NULL AND password_reset_required = True) so normal password accounts
        # cannot be implicitly linked while keeping an active registration password.
        if (
            not user
            or user.is_active is not True
            or user.password_reset_required is not True
        ):
            db.rollback()
            return False, "invalid_token", INVALID_TOKEN_MESSAGE

        # Capture timestamp AFTER acquiring the User row lock so expiry is evaluated
        # at consumption time rather than before a potentially long lock wait.
        now = _utc_now_naive()
        token_row = _consume_token_atomic(db, token_hash, now, expected_user_id=user.id)
        if not token_row:
            return False, "invalid_token", INVALID_TOKEN_MESSAGE

        if normalize_email(user.email) != token_row.email:
            db.rollback()
            return False, "invalid_token", INVALID_TOKEN_MESSAGE

        verified_sub = verified_claims["sub"]
        verified_email = normalize_email(verified_claims["email"])

        if verified_email != token_row.email:
            db.rollback()
            return (
                False,
                "email_mismatch",
                "Google account email does not match the recovery account.",
            )

        if user.google_sub is not None:
            db.rollback()
            return (
                False,
                "already_linked",
                "This account is already linked to a different Google identity.",
            )

        other_owner = (
            db.query(User.id)
            .filter(User.google_sub == verified_sub, User.id != user.id)
            .first()
        )
        if other_owner is not None:
            db.rollback()
            return (
                False,
                "already_linked",
                "This Google account is already linked to another user.",
            )

        # Atomically link google_sub and increment token_version to revoke prior JWTs.
        # Intentionally leave password_reset_required=True unchanged.
        update_values = {
            User.google_sub: verified_sub,
            User.token_version: func.coalesce(User.token_version, 0) + 1,
        }

        try:
            updated = (
                db.query(User)
                .filter(
                    User.id == user.id,
                    User.is_active.is_(True),
                    User.google_sub.is_(None),
                    User.password_reset_required.is_(True),
                )
                .update(update_values, synchronize_session=False)
            )
            if updated != 1:
                db.rollback()
                return (
                    False,
                    "already_linked",
                    "This account is already linked to a different Google identity.",
                )
            _invalidate_other_tokens_for_user(db, user.id, now)
            db.commit()
        except IntegrityError:
            db.rollback()
            return (
                False,
                "already_linked",
                "This Google account is already linked to another user.",
            )

        return (
            True,
            None,
            "Google account linked successfully. You can now sign in with Google.",
        )


recovery_service = RecoveryService()
