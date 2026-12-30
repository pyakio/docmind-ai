"""Focused regression tests for Wave 4B-15:
1. Recovery-token expiry timestamp is captured AFTER acquiring the User row lock
   for both reset_password_with_token and recover_google_with_token.
2. ChromaDB client close() is called on both normal exit and simulated failure
   before TemporaryDirectory removal.
"""

import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.core.config import PROJECT_ROOT, settings
from app.core.security import get_password_hash
from app.db.models import PasswordResetToken, User
from app.db.session import SessionLocal, init_db
from app.services import recovery_service as recovery_mod
from app.services.recovery_service import hash_recovery_token, recovery_service
from tests.security import test_wave4b4_reliability as w4b4_mod

init_db()


def _seed_user_and_token(db, *, expires_in_seconds: int = 30, password_reset_required: bool = False):
    tag = uuid.uuid4().hex[:8]
    email = f"w4b15.{tag}@example.com"
    old_hash = get_password_hash("OldStrongPass!2026")
    user = User(
        full_name="Wave 4B15 User",
        email=email,
        hashed_password=old_hash,
        is_active=True,
        password_reset_required=password_reset_required,
        token_version=0,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    base_now = datetime.now(timezone.utc).replace(tzinfo=None)
    raw_token = f"tok_{uuid.uuid4().hex}"
    tok = PasswordResetToken(
        user_id=user.id,
        email=email.lower(),
        token_hash=hash_recovery_token(raw_token),
        expires_at=base_now + timedelta(seconds=expires_in_seconds),
        created_at=base_now - timedelta(minutes=10),
    )
    db.add(tok)
    db.commit()
    db.refresh(tok)
    return user, raw_token, tok, base_now, old_hash


def test_wave4b15_uses_isolated_database():
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    prod_db = (PROJECT_ROOT / "data" / "docmind.db").resolve()
    configured_db = Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve()
    assert configured_db == isolated_db.resolve()
    assert configured_db != prod_db


def test_reset_password_uses_post_lock_timestamp_for_expiry():
    """If token expires while waiting on User lock, reset_password_with_token rejects it."""
    db = SessionLocal()
    try:
        user, raw_token, tok, base_now, old_hash = _seed_user_and_token(db, expires_in_seconds=10)
        clock = {"now": base_now}  # unexpired before lock wait
        orig_lock = recovery_mod._lock_user_for_token

        def _lock_then_advance(*args, **kwargs):
            locked_user = orig_lock(*args, **kwargs)
            # Simulate token expiring while waiting to acquire the User row lock
            clock["now"] = base_now + timedelta(seconds=11)
            return locked_user

        with (
            patch.object(recovery_mod, "_utc_now_naive", side_effect=lambda: clock["now"]),
            patch.object(recovery_mod, "_lock_user_for_token", side_effect=_lock_then_advance),
        ):
            ok, msg = recovery_service.reset_password_with_token(
                db, raw_token, "BrandNewPass!2026"
            )
        assert ok is False and msg == recovery_mod.INVALID_TOKEN_MESSAGE

        db.expire_all()
        reloaded_user = db.query(User).filter(User.id == user.id).first()
        reloaded_tok = db.query(PasswordResetToken).filter(PasswordResetToken.id == tok.id).first()
        assert reloaded_user.hashed_password == old_hash
        assert int(reloaded_user.token_version or 0) == 0
        assert reloaded_tok.used_at is None

        # Valid unexpired token after lock wait still succeeds
        clock["now"] = base_now + timedelta(seconds=5)
        with patch.object(recovery_mod, "_utc_now_naive", side_effect=lambda: clock["now"]):
            ok2, err2 = recovery_service.reset_password_with_token(
                db, raw_token, "BrandNewPass!2026"
            )
        assert ok2 is True and err2 is None
    finally:
        db.close()


def test_google_recovery_uses_post_lock_timestamp_for_expiry():
    """If token expires while waiting on User lock, recover_google_with_token rejects it."""
    db = SessionLocal()
    try:
        user, raw_token, tok, base_now, old_hash = _seed_user_and_token(
            db, expires_in_seconds=10, password_reset_required=True
        )
        clock = {"now": base_now}
        orig_lock = recovery_mod._lock_user_for_token

        def _lock_then_advance(*args, **kwargs):
            locked_user = orig_lock(*args, **kwargs)
            clock["now"] = base_now + timedelta(seconds=11)
            return locked_user

        with (
            patch.object(recovery_mod, "_utc_now_naive", side_effect=lambda: clock["now"]),
            patch.object(recovery_mod, "_lock_user_for_token", side_effect=_lock_then_advance),
        ):
            ok, code, _ = recovery_service.recover_google_with_token(
                db,
                raw_token,
                {"sub": f"gsub_{uuid.uuid4().hex[:8]}", "email": user.email},
            )
        assert ok is False and code == "invalid_token"

        db.expire_all()
        reloaded_user = db.query(User).filter(User.id == user.id).first()
        reloaded_tok = db.query(PasswordResetToken).filter(PasswordResetToken.id == tok.id).first()
        assert reloaded_user.hashed_password == old_hash
        assert reloaded_user.google_sub is None
        assert int(reloaded_user.token_version or 0) == 0
        assert reloaded_tok.used_at is None
    finally:
        db.close()


def test_wave4b4_chroma_client_closed_on_normal_and_failure_exit():
    """Ensure test_wave4b4_reliability closes Chroma client before temp-dir removal on error too."""
    fake_store = MagicMock()
    fake_store.client = MagicMock()
    fake_store.get_or_create_collection.side_effect = RuntimeError("simulated test failure")

    with patch.object(w4b4_mod, "ChromaVectorStore", return_value=fake_store):
        failed = False
        try:
            w4b4_mod.test_chroma_interrupted_sqlite_metadata_cleanup_on_retry()
        except RuntimeError as exc:
            failed = "simulated test failure" in str(exc)
        assert failed
        fake_store.client.close.assert_called_once()

    # Normal execution closes real client cleanly and removes temp directory
    w4b4_mod.test_chroma_interrupted_sqlite_metadata_cleanup_on_retry()


if __name__ == "__main__":
    tests = [
        test_wave4b15_uses_isolated_database,
        test_reset_password_uses_post_lock_timestamp_for_expiry,
        test_google_recovery_uses_post_lock_timestamp_for_expiry,
        test_wave4b4_chroma_client_closed_on_normal_and_failure_exit,
    ]
    for fn in tests:
        fn()
        print(f"✓ {fn.__name__} PASSED")
    print(f"ALL {len(tests)} WAVE 4B-15 TESTS PASSED!")
