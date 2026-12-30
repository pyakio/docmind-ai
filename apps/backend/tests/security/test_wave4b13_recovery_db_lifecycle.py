"""Focused pool-lifecycle tests for Wave 4B-13:
Recovery email delivery must not trigger post-commit ORM refreshes or hold a
pooled DB connection open while send_recovery_email() executes.

Uses a real SQLAlchemy QueuePool with live checkout/checkin event listeners
and SQL before_cursor_execute instrumentation against isolated temporary SQLite DBs.
"""

import sys
import tempfile
import threading
import uuid
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.core.config import PROJECT_ROOT, settings
from app.core.security import get_password_hash
from app.db.base import Base
from app.db.models import PasswordResetToken, User
from app.services import recovery_service as recovery_mod
from app.services.email_service import EmailDeliveryError
from app.services.recovery_service import hash_recovery_token, recovery_service


def _build_pooled_env(tmpdir: str, *, pool_size: int = 2, max_overflow: int = 0, pool_timeout: float = 2.0):
    db_path = Path(tmpdir) / f"w4b13_{uuid.uuid4().hex[:8]}.db"
    eng = create_engine(
        f"sqlite:///{db_path}",
        poolclass=QueuePool,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=pool_timeout,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=eng)
    PooledSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=eng)

    active_conns: set[int] = set()
    pool_events: list[tuple[str, int]] = []
    sql_events: list[str] = []
    lock = threading.Lock()

    def _on_checkout(dbapi_conn, conn_record, conn_proxy):
        with lock:
            cid = id(conn_record)
            active_conns.add(cid)
            pool_events.append(("checkout", cid))

    def _on_checkin(dbapi_conn, conn_record):
        with lock:
            cid = id(conn_record)
            active_conns.discard(cid)
            pool_events.append(("checkin", cid))

    def _on_sql(conn, cursor, statement, parameters, context, executemany):
        with lock:
            sql_events.append(" ".join(statement.upper().split()))

    event.listen(eng, "checkout", _on_checkout)
    event.listen(eng, "checkin", _on_checkin)
    event.listen(eng, "before_cursor_execute", _on_sql)

    def _cleanup():
        event.remove(eng, "checkout", _on_checkout)
        event.remove(eng, "checkin", _on_checkin)
        event.remove(eng, "before_cursor_execute", _on_sql)
        eng.dispose()

    return eng, PooledSessionLocal, active_conns, pool_events, sql_events, lock, _cleanup


def _seed_user(SessionFactory, email: str | None = None):
    s = SessionFactory()
    try:
        user_email = email or f"rec.{uuid.uuid4().hex[:8]}@example.com"
        user = User(
            full_name="Recovery User",
            email=user_email,
            hashed_password=get_password_hash("StrongPass!2026"),
            is_active=True,
            password_reset_required=False,
        )
        s.add(user)
        s.commit()
        s.refresh(user)
        return user.id, user_email
    finally:
        s.close()


def test_wave4b13_uses_isolated_database():
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    prod_db = (PROJECT_ROOT / "data" / "docmind.db").resolve()
    configured_db = Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve()
    assert configured_db == isolated_db.resolve()
    assert configured_db != prod_db


def test_a_b_d_no_post_commit_refresh_and_connection_released_before_email():
    """Tests A, B & D: No SELECT refresh after INSERT, pool checkedout == 0 at email send, valid token."""
    with tempfile.TemporaryDirectory() as tmpdir:
        eng, SL, active_conns, pool_events, sql_events, lock, cleanup = _build_pooled_env(
            tmpdir, pool_size=2, max_overflow=0
        )
        try:
            user_id, email = _seed_user(SL)
            with lock:
                pool_events.clear()
                sql_events.clear()

            sent: dict[str, object] = {}

            def _capture_email(to_email: str, reset_url: str):
                with lock:
                    sent["checked_out_during_send"] = len(active_conns)
                    sent["pool_checkedout_during_send"] = eng.pool.checkedout()
                    sent["sql_before_send"] = list(sql_events)
                sent["to_email"] = to_email
                sent["reset_url"] = reset_url

            db = SL()
            try:
                with patch.object(
                    recovery_mod.email_service, "send_recovery_email", side_effect=_capture_email
                ):
                    recovery_service.request_password_reset(db, email)
                assert not db.in_transaction(), "Session must not hold an open transaction after email send"
            finally:
                db.close()

            # Test B: pool connection returned BEFORE send_recovery_email() started
            assert sent["checked_out_during_send"] == 0, f"Connection held during email send: {sent}"
            assert sent["pool_checkedout_during_send"] == 0

            # Test A: no post-INSERT SELECT refresh queries fired (no expired ORM attribute read after commit)
            sqls = sent["sql_before_send"]
            insert_idx = next(i for i, s in enumerate(sqls) if s.startswith("INSERT INTO PASSWORD_RESET_TOKENS"))
            post_insert_selects = [s for s in sqls[insert_idx + 1 :] if s.startswith("SELECT ")]
            assert post_insert_selects == [], f"Unexpected post-commit ORM refresh SELECTs: {post_insert_selects}"

            # Test D: recipient, link, persisted hashed token, and single-use semantics
            assert sent["to_email"] == email
            raw_token = sent["reset_url"].split("#token=", 1)[1]
            verify_db = SL()
            try:
                row = (
                    verify_db.query(PasswordResetToken)
                    .filter(PasswordResetToken.user_id == user_id)
                    .first()
                )
                assert row is not None
                assert row.token_hash == hash_recovery_token(raw_token)
                assert row.invalidated_at is None
                assert row.used_at is None

                ok, err = recovery_service.reset_password_with_token(
                    verify_db, raw_token, "BrandNewPass!2026"
                )
                assert ok is True and err is None
                ok_again, _ = recovery_service.reset_password_with_token(
                    verify_db, raw_token, "AnotherPass!2026"
                )
                assert ok_again is False
            finally:
                verify_db.close()

            with lock:
                assert len(active_conns) == 0
                assert any(e[0] == "checkout" for e in pool_events)
                assert any(e[0] == "checkin" for e in pool_events)
        finally:
            cleanup()


def test_c_slow_email_delivery_does_not_hold_db_connection():
    """Test C: While send_recovery_email() waits, another DB session can freely use the sole pool slot."""
    with tempfile.TemporaryDirectory() as tmpdir:
        eng, SL, active_conns, _, _, lock, cleanup = _build_pooled_env(
            tmpdir, pool_size=1, max_overflow=0, pool_timeout=1.5
        )
        try:
            _, email = _seed_user(SL)
            email_started = threading.Event()
            release_email = threading.Event()
            worker_err: list[BaseException] = []

            def _slow_email(_to: str, _url: str):
                email_started.set()
                assert release_email.wait(timeout=5.0)

            def _bg_worker():
                try:
                    with (
                        patch.object(recovery_mod, "SessionLocal", SL),
                        patch.object(
                            recovery_mod.email_service,
                            "send_recovery_email",
                            side_effect=_slow_email,
                        ),
                    ):
                        recovery_service.request_password_reset_in_background(email)
                except BaseException as exc:
                    worker_err.append(exc)

            t = threading.Thread(target=_bg_worker)
            t.start()
            try:
                assert email_started.wait(timeout=5.0)
                with lock:
                    assert len(active_conns) == 0, f"Pool slot held during slow email: {active_conns}"
                # Acquire the sole pool connection while email delivery is still blocked
                other_db = SL()
                try:
                    assert other_db.query(User).count() == 1
                finally:
                    other_db.close()
            finally:
                release_email.set()
                t.join(timeout=5.0)

            assert not worker_err, worker_err
            with lock:
                assert len(active_conns) == 0
        finally:
            cleanup()


def test_e_email_failure_semantics_and_pool_cleanup():
    """Test E: definite=True invalidates token & releases conn; definite=False & generic Exception retain token & release conn."""
    with tempfile.TemporaryDirectory() as tmpdir:
        eng, SL, active_conns, _, _, lock, cleanup = _build_pooled_env(
            tmpdir, pool_size=1, max_overflow=0, pool_timeout=1.5
        )
        try:
            # 1. Definite rejection -> invalidates token and checks connection back in
            u1_id, e1 = _seed_user(SL)
            db = SL()
            try:
                with patch.object(
                    recovery_mod.email_service,
                    "send_recovery_email",
                    side_effect=EmailDeliveryError("SMTP 550 rejected", definite=True),
                ):
                    recovery_service.request_password_reset(db, e1)
                assert not db.in_transaction()
                with lock:
                    assert len(active_conns) == 0
            finally:
                db.close()
            chk = SL()
            try:
                t1 = chk.query(PasswordResetToken).filter(PasswordResetToken.user_id == u1_id).first()
                assert t1 is not None and t1.invalidated_at is not None
            finally:
                chk.close()

            # 2. Uncertain failure (definite=False) -> retains committed token and checks connection back in
            u2_id, e2 = _seed_user(SL)
            db = SL()
            try:
                with patch.object(
                    recovery_mod.email_service,
                    "send_recovery_email",
                    side_effect=EmailDeliveryError("SMTP timeout", definite=False),
                ):
                    recovery_service.request_password_reset(db, e2)
                assert not db.in_transaction()
                with lock:
                    assert len(active_conns) == 0
            finally:
                db.close()
            chk = SL()
            try:
                t2 = chk.query(PasswordResetToken).filter(PasswordResetToken.user_id == u2_id).first()
                assert t2 is not None and t2.invalidated_at is None
            finally:
                chk.close()

            # 3. Unexpected exception -> retains committed token and checks connection back in
            u3_id, e3 = _seed_user(SL)
            db = SL()
            try:
                with patch.object(
                    recovery_mod.email_service,
                    "send_recovery_email",
                    side_effect=RuntimeError("unexpected socket reset"),
                ):
                    recovery_service.request_password_reset(db, e3)
                assert not db.in_transaction()
                with lock:
                    assert len(active_conns) == 0
            finally:
                db.close()
            chk = SL()
            try:
                t3 = chk.query(PasswordResetToken).filter(PasswordResetToken.user_id == u3_id).first()
                assert t3 is not None and t3.invalidated_at is None
            finally:
                chk.close()
        finally:
            cleanup()


def test_f_concurrent_recovery_requests_constrained_pool():
    """Test F: Multiple simultaneous recovery emails finish without pool starvation on pool_size=1."""
    with tempfile.TemporaryDirectory() as tmpdir:
        eng, SL, active_conns, _, _, lock, cleanup = _build_pooled_env(
            tmpdir, pool_size=1, max_overflow=0, pool_timeout=3.0
        )
        try:
            emails = [_seed_user(SL)[1] for _ in range(4)]
            all_in_email = threading.Barrier(4)
            sent_to: list[str] = []
            errors: list[BaseException] = []

            def _coordinated_email(to_email: str, _url: str):
                # All 4 threads are inside send_recovery_email at the SAME instant
                # while QueuePool only allows 1 checked-out DB connection!
                all_in_email.wait(timeout=5.0)
                with lock:
                    assert len(active_conns) == 0, f"Connection held during concurrent send: {active_conns}"
                    sent_to.append(to_email)

            def _worker(addr: str):
                try:
                    recovery_service.request_password_reset_in_background(addr)
                except BaseException as exc:
                    with lock:
                        errors.append(exc)

            with (
                patch.object(recovery_mod, "SessionLocal", SL),
                patch.object(
                    recovery_mod.email_service,
                    "send_recovery_email",
                    side_effect=_coordinated_email,
                ),
            ):
                threads = [threading.Thread(target=_worker, args=(addr,)) for addr in emails]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=10.0)
                    assert not t.is_alive(), "Concurrent recovery worker timed out"

            assert not errors, f"Concurrent recovery errors: {errors}"
            assert sorted(sent_to) == sorted(emails)
            with lock:
                assert len(active_conns) == 0
        finally:
            cleanup()


if __name__ == "__main__":
    tests = [
        test_wave4b13_uses_isolated_database,
        test_a_b_d_no_post_commit_refresh_and_connection_released_before_email,
        test_c_slow_email_delivery_does_not_hold_db_connection,
        test_e_email_failure_semantics_and_pool_cleanup,
        test_f_concurrent_recovery_requests_constrained_pool,
    ]
    for fn in tests:
        fn()
        print(f"✓ {fn.__name__} PASSED")
    print(f"ALL {len(tests)} WAVE 4B-13 TESTS PASSED!")
