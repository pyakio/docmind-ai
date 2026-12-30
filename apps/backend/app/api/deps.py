"""Common FastAPI dependencies for authentication, database session, and rate limiting."""

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from jose import jwt, JWTError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import (
    forgot_password_rate_limiter,
    login_rate_limiter,
    recovery_confirm_rate_limiter,
    register_rate_limiter,
)
from app.db.session import get_db
from app.db.models import User

oauth2_scheme = OAuth2PasswordBearer(tokenUrl=f"{settings.API_V1_STR}/auth/login")


def check_register_rate_limit(request: Request) -> None:
    """Enforce rate limits on registration attempts."""
    register_rate_limiter.check_rate_limit(request)


def check_login_rate_limit(request: Request) -> None:
    """Enforce rate limits on login attempts."""
    login_rate_limiter.check_rate_limit(request)


def check_forgot_password_rate_limit(request: Request) -> None:
    """Enforce rate limits on password recovery email requests."""
    forgot_password_rate_limiter.check_rate_limit(request)


def check_recovery_confirm_rate_limit(request: Request) -> None:
    """Enforce rate limits on password reset and Google recovery confirmations."""
    recovery_confirm_rate_limiter.check_rate_limit(request)


def get_current_user(
    token: str = Depends(oauth2_scheme),
    db: Session = Depends(get_db)
) -> User:
    """Dependency retrieving the authenticated user from bearer JWT token."""
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate authentication credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )

    if not (settings.SECRET_KEY or "").strip():
        raise credentials_exception

    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        user_id = payload.get("sub")
        if user_id is None:
            raise credentials_exception
        int_user_id = int(user_id)
        # Missing 'ver' claim is treated as version 0 for pre-revocation tokens
        raw_ver = payload.get("ver", 0)
        if isinstance(raw_ver, bool) or not isinstance(raw_ver, int) or raw_ver < 0:
            raise credentials_exception
        token_ver = raw_ver
    except (JWTError, ValueError, TypeError):
        raise credentials_exception

    user = db.query(User).filter(User.id == int_user_id).first()
    if user is None:
        raise credentials_exception
    if user.is_active is not True:
        raise credentials_exception
    if token_ver != int(user.token_version or 0):
        raise credentials_exception
    return user
