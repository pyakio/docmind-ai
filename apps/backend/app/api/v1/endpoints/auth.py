"""Authentication endpoints for DocMind AI."""

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from google.auth import exceptions as google_auth_exceptions
from sqlalchemy.orm import Session

from app.api.deps import (
    get_db,
    get_current_user,
    check_register_rate_limit,
    check_login_rate_limit,
    check_forgot_password_rate_limit,
    check_recovery_confirm_rate_limit,
)
from app.core.config import settings
from app.core.logging import get_logger
from app.core.security import verify_google_id_token
from app.db.models import User
from app.services.auth_service import auth_service
from app.services.recovery_service import GENERIC_FORGOT_PASSWORD_MESSAGE, recovery_service
from app.schemas.auth import (
    UserRegisterSchema,
    UserLoginSchema,
    TokenSchema,
    UserResponseSchema,
    ForgotPasswordSchema,
    ResetPasswordSchema,
    RecoverGoogleSchema,
    GoogleLoginSchema,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/auth", tags=["Authentication"])


@router.post(
    "/register",
    response_model=TokenSchema,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(check_register_rate_limit)]
)
def register(user_in: UserRegisterSchema, db: Session = Depends(get_db)):
    """Register a new user with bcrypt password hashing."""
    new_user, error = auth_service.register_user(db, user_in)
    if error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=error
        )

    access_token = auth_service.create_user_token(new_user)
    return auth_service.build_token_response(new_user, access_token)


@router.post(
    "/login",
    response_model=TokenSchema,
    dependencies=[Depends(check_login_rate_limit)]
)
def login(login_data: UserLoginSchema, db: Session = Depends(get_db)):
    """Authenticate user with email & password, returning JWT token."""
    user, error_code = auth_service.authenticate_user_with_status(db, login_data)
    if error_code == "password_reset_required":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Password reset is required before signing in with a password.",
        )
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    access_token = auth_service.create_user_token(user)
    return auth_service.build_token_response(user, access_token)


@router.get("/me", response_model=UserResponseSchema)
def read_current_user(current_user: User = Depends(get_current_user)):
    """Fetch profile details of the current logged-in user."""
    return current_user


@router.post(
    "/forgot-password",
    dependencies=[Depends(check_forgot_password_rate_limit)],
)
def forgot_password(data: ForgotPasswordSchema, background_tasks: BackgroundTasks):
    """Queue password-reset processing asynchronously to prevent timing enumeration (CWE-208)."""
    background_tasks.add_task(
        recovery_service.request_password_reset_in_background,
        data.email,
    )
    return {
        "message": GENERIC_FORGOT_PASSWORD_MESSAGE,
        "status": "success",
    }


@router.post(
    "/reset-password",
    dependencies=[Depends(check_recovery_confirm_rate_limit)],
)
def reset_password(data: ResetPasswordSchema, db: Session = Depends(get_db)):
    """Verify a single-use recovery token and set a new full-length password."""
    ok, error = recovery_service.reset_password_with_token(
        db, data.token, data.new_password
    )
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=error,
        )
    return {
        "message": "Your password has been updated. You can now sign in.",
        "status": "success",
    }


@router.post(
    "/recover-google",
    dependencies=[Depends(check_recovery_confirm_rate_limit)],
)
def recover_google_account(data: RecoverGoogleSchema, db: Session = Depends(get_db)):
    """Link a verified Google identity to a recovery account without issuing a JWT."""
    client_id = (settings.GOOGLE_CLIENT_ID or "").strip()
    if not client_id:
        logger.warning("[Auth] Google recovery rejected: GOOGLE_CLIENT_ID is not configured.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google authentication is not configured. Set GOOGLE_CLIENT_ID on the server.",
        )

    try:
        verified_claims = verify_google_id_token(data.id_token, client_id)
    except RuntimeError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google authentication is not configured. Set GOOGLE_CLIENT_ID on the server.",
        )
    except google_auth_exceptions.TransportError:
        logger.error("[Auth] Failed to reach Google token verification service during recovery.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to verify Google authentication credentials at this time.",
        )
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired Google authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    ok, error_code, message = recovery_service.recover_google_with_token(
        db, data.token, verified_claims
    )
    if not ok:
        if error_code == "email_mismatch":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=message)
        if error_code == "already_linked":
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=message)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=message)

    return {
        "message": message,
        "status": "success",
    }


@router.post(
    "/google",
    response_model=TokenSchema,
    dependencies=[Depends(check_login_rate_limit)],
)
def google_login(data: GoogleLoginSchema, db: Session = Depends(get_db)):
    """Authenticate or auto-register using a verified Google OAuth2 ID token."""
    client_id = (settings.GOOGLE_CLIENT_ID or "").strip()
    if not client_id:
        logger.warning("[Auth] Google login rejected: GOOGLE_CLIENT_ID is not configured.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google authentication is not configured. Set GOOGLE_CLIENT_ID on the server.",
        )

    try:
        verified_claims = verify_google_id_token(data.id_token, client_id)
    except RuntimeError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google authentication is not configured. Set GOOGLE_CLIENT_ID on the server.",
        )
    except google_auth_exceptions.TransportError:
        logger.error("[Auth] Failed to reach Google token verification service.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to verify Google authentication credentials at this time.",
        )
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired Google authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user, error = auth_service.google_authenticate(db, verified_claims)
    if error == "inactive_account":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired Google authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=error,
        )

    access_token = auth_service.create_user_token(user)
    return auth_service.build_token_response(user, access_token)
