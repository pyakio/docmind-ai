"""Focused regression tests for Wave 4B-17 (GitHub PR #1 CodeRabbit findings):
1. Major: Unicode email normalization across get_user_by_email, registration,
   Google lookup, password recovery, and SQLite collision-check/migration (no ICU).
2. Minor 1: Chroma persists cleanup intent BEFORE catalog inspection.
3. Minor 2: Owner-scoped GET /api/v1/documents/pending-deletions keeps failed
   deletions recoverable while keeping tombstones hidden from normal list & chat.
4. Minor 3: Recovery emails include Google-link instructions only for eligible
   legacy accounts (google_sub IS NULL AND password_reset_required=True).
"""

import sys
import tempfile
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.core.config import PROJECT_ROOT, settings
from app.core.constants import DOCUMENT_STATUS_DELETING, DOCUMENT_STATUS_READY
from app.core.security import create_access_token, get_password_hash
from app.db.base import Base
from app.db.models import Document, User
from app.db.session import (
    EMAIL_CI_INDEX_NAME,
    SessionLocal,
    ensure_users_email_ci_unique_index,
    init_db,
)
from app.main import app
from app.rag.vectorstore.chroma import ChromaVectorStore
from app.schemas.auth import UserLoginSchema, UserRegisterSchema
from app.services import recovery_service as recovery_mod
from app.services.auth_service import auth_service
from app.services.email_service import _build_recovery_email_text
from app.services.recovery_service import recovery_service

init_db()
client = TestClient(app)


def test_wave4b17_uses_isolated_database():
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    prod_db = (PROJECT_ROOT / "data" / "docmind.db").resolve()
    configured_db = Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve()
    assert configured_db == isolated_db.resolve()
    assert configured_db != prod_db


def test_unicode_email_normalization_lookups_registration_google_and_recovery():
    """Uppercase non-ASCII local parts work across login, register, Google, and recovery on SQLite."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "unicode_email.db"
        eng = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(bind=eng)
        SL = sessionmaker(autocommit=False, autoflush=False, bind=eng)
        try:
            # Confirm SQLite build is non-ICU (SQL lower() leaves Ü uppercase)
            with closing(eng.raw_connection()) as rc:
                assert rc.driver_connection.execute("SELECT lower('Üser')").fetchone()[0] == "Üser"

            raw_upper = "Üser@example.com"
            lower_norm = "üser@example.com"
            pwd = "StrongUnicodePass!2026"

            # Insert legacy un-normalized row directly, then run the startup migration
            # (mirroring app/main.py running init_db() before accepting requests).
            s = SL()
            try:
                u = User(
                    full_name="Unicode Legacy",
                    email=raw_upper,
                    hashed_password=get_password_hash(pwd),
                    is_active=True,
                    password_reset_required=False,
                    token_version=0,
                )
                s.add(u)
                s.commit()
                s.refresh(u)
                orig_id = u.id
            finally:
                s.close()

            # Migration rewrites stored Üser@example.com -> üser@example.com idempotently
            ensure_users_email_ci_unique_index(eng)
            ensure_users_email_ci_unique_index(eng)

            s = SL()
            try:
                reloaded = s.query(User).filter(User.id == orig_id).first()
                assert reloaded is not None and reloaded.email == lower_norm

                # 1. get_user_by_email finds migrated account via üser@example.com and Üser@example.com
                found = auth_service.get_user_by_email(s, lower_norm)
                assert found is not None and found.id == orig_id
                found_upper = auth_service.get_user_by_email(s, raw_upper)
                assert found_upper is not None and found_upper.id == orig_id

                # 2. Login succeeds with normalized lowercase input
                authed, err = auth_service.authenticate_user_with_status(
                    s, UserLoginSchema(email=lower_norm, password=pwd)
                )
                assert authed is not None and authed.id == orig_id and err is None

                # 3. Duplicate registration with lowercase or uppercase equivalent is rejected
                dup, dup_err = auth_service.register_user(
                    s,
                    UserRegisterSchema(
                        full_name="Dup User",
                        email=lower_norm,
                        password="AnotherStrongPass!2026",
                    ),
                )
                assert dup is None and dup_err is not None

                # 4. Google lookup detects existing account and refuses silent auto-link
                g_user, g_err = auth_service.google_authenticate(
                    s,
                    {"sub": "gsub_unicode_1", "email": lower_norm, "name": "Unicode"},
                )
                assert g_user is None and "already exists" in (g_err or "").lower()

                # 5. Password recovery locates the account and sends email
                sent: list[str] = []
                with patch.object(
                    recovery_mod.email_service,
                    "send_recovery_email",
                    side_effect=lambda to, url, **_kw: sent.append(to),
                ):
                    recovery_service.request_password_reset(s, lower_norm)
                assert len(sent) == 1

                # 6. Unknown non-ASCII addresses use ux_users_email_lower and NEVER full-scan users
                with closing(eng.raw_connection()) as rc:
                    plan = rc.driver_connection.execute(
                        "EXPLAIN QUERY PLAN SELECT * FROM users WHERE lower(trim(email)) = ?",
                        ("nobody_ü@example.com",),
                    ).fetchall()
                plan_text = " ".join(str(row[-1]) for row in plan)
                assert EMAIL_CI_INDEX_NAME in plan_text, f"Expected index lookup, got: {plan_text}"
                assert "SCAN USERS" not in plan_text.upper(), f"Unexpected table scan: {plan_text}"

                captured_sql: list[str] = []

                def _on_sql(_conn, _cursor, statement, _params, _ctx, _many):
                    captured_sql.append(" ".join(statement.split()).lower())

                event.listen(eng, "before_cursor_execute", _on_sql)
                try:
                    assert auth_service.get_user_by_email(s, "nobody_ü@example.com") is None
                    assert len(captured_sql) == 1, f"Expected 1 indexed query, got: {captured_sql}"
                    assert "lower(trim(users.email))" in captured_sql[0]

                    captured_sql.clear()
                    with patch.object(
                        recovery_mod.email_service,
                        "send_recovery_email",
                    ) as mock_send:
                        recovery_service.request_password_reset(s, "nobody_ü@example.com")
                    mock_send.assert_not_called()
                    user_selects = [q for q in captured_sql if "from users" in q]
                    assert len(user_selects) == 1, f"Expected single indexed user lookup in recovery: {user_selects}"
                    assert "lower(trim(users.email))" in user_selects[0]
                finally:
                    event.remove(eng, "before_cursor_execute", _on_sql)
            finally:
                s.close()
        finally:
            eng.dispose()


def test_unicode_email_migration_detects_collision_and_rolls_back():
    """Python normalization collision check detects Üser@... vs üser@... on SQLite without ICU."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "unicode_collision.db"
        eng = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        try:
            with eng.begin() as conn:
                conn.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY, email VARCHAR NOT NULL)")
                conn.exec_driver_sql("INSERT INTO users (id, email) VALUES (1, 'Üser@example.com')")
                conn.exec_driver_sql("INSERT INTO users (id, email) VALUES (2, 'üser@example.com')")

            failed = False
            try:
                ensure_users_email_ci_unique_index(eng)
            except RuntimeError as exc:
                failed = "duplicate email" in str(exc).lower()
            assert failed, "Expected Unicode collision detection to refuse index creation"

            # Verify no rows were modified and index was not created
            with eng.connect() as conn:
                emails = [r[0] for r in conn.exec_driver_sql("SELECT email FROM users ORDER BY id").fetchall()]
                assert emails == ["Üser@example.com", "üser@example.com"]
                idx = conn.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type='index' AND name=?",
                    (EMAIL_CI_INDEX_NAME,),
                ).fetchone()
                assert idx is None
        finally:
            eng.dispose()


def test_chroma_persists_cleanup_intent_before_catalog_inspection():
    """Transient catalog read failure still leaves collection registered for retry."""
    with tempfile.TemporaryDirectory() as tmpdir:
        with patch.object(settings, "CHROMADB_DIR", tmpdir):
            store = ChromaVectorStore()
            try:
                col_name = f"intent_{uuid.uuid4().hex[:8]}"
                with patch.object(store, "_read_catalog_state", return_value=(None, [], set())):
                    assert store.delete_collection(col_name) is False
                assert col_name in store.list_pending_deletes()

                # Same when _read_all_collection_segment_ids fails
                col_name2 = f"intent2_{uuid.uuid4().hex[:8]}"
                with (
                    patch.object(store, "_read_catalog_state", return_value=(True, [], set())),
                    patch.object(store, "_read_all_collection_segment_ids", return_value=None),
                ):
                    assert store.delete_collection(col_name2) is False
                assert col_name2 in store.list_pending_deletes()

                # Unreadable registry still fails closed without calling catalog read
                with (
                    patch.object(store, "_load_pending_deletes", return_value=None),
                    patch.object(store, "_read_catalog_state") as mock_cat,
                ):
                    assert store.delete_collection("unreadable_col") is False
                    mock_cat.assert_not_called()
            finally:
                close_fn = getattr(store.client, "close", None)
                if callable(close_fn):
                    close_fn()


def test_pending_deletions_endpoint_owner_scoped_and_hidden_from_normal_list():
    """Deleting tombstones stay hidden from GET /documents but recoverable via GET /pending-deletions."""
    db = SessionLocal()
    try:
        def _mk_user(tag: str):
            u = User(
                full_name=f"Del {tag}",
                email=f"del.{tag}.{uuid.uuid4().hex[:8]}@example.com",
                hashed_password=get_password_hash("StrongPass!2026"),
                is_active=True,
                password_reset_required=False,
            )
            db.add(u)
            db.commit()
            db.refresh(u)
            tok = create_access_token(subject=u.id, token_version=int(u.token_version or 0))
            return u, {"Authorization": f"Bearer {tok}"}

        user_a, headers_a = _mk_user("a")
        _, headers_b = _mk_user("b")

        doc_ready = Document(
            user_id=user_a.id,
            filename="keep.txt",
            file_type=".txt",
            file_size=10,
            file_path="/tmp/keep_4b17.txt",
            chunk_count=1,
            vector_collection_name=f"col_keep_{uuid.uuid4().hex[:6]}",
            status=DOCUMENT_STATUS_READY,
        )
        doc_del = Document(
            user_id=user_a.id,
            filename="stuck.txt",
            file_type=".txt",
            file_size=20,
            file_path="/tmp/stuck_4b17.txt",
            chunk_count=0,
            vector_collection_name=f"col_del_{uuid.uuid4().hex[:6]}",
            status=DOCUMENT_STATUS_DELETING,
        )
        db.add_all([doc_ready, doc_del])
        db.commit()
        db.refresh(doc_ready)
        db.refresh(doc_del)

        normal_list = client.get("/api/v1/documents", headers=headers_a).json()
        assert all(d["id"] != doc_del.id for d in normal_list)
        assert any(d["id"] == doc_ready.id for d in normal_list)

        pending_a = client.get("/api/v1/documents/pending-deletions", headers=headers_a).json()
        assert [d["id"] for d in pending_a] == [doc_del.id]

        # Owner isolation: User B must never see User A's pending deletion
        pending_b = client.get("/api/v1/documents/pending-deletions", headers=headers_b).json()
        assert all(d["id"] != doc_del.id for d in pending_b)
    finally:
        db.close()


def test_recovery_email_google_instructions_restricted_to_eligible_legacy_accounts():
    """Ordinary password accounts do not receive Google-link instructions; legacy accounts do."""
    ordinary_text = _build_recovery_email_text(
        "https://app.example.com/reset-password#token=abc", 30, include_google_recovery=False
    )
    assert "reset your password" in ordinary_text.lower()
    assert "google" not in ordinary_text.lower()

    legacy_text = _build_recovery_email_text(
        "https://app.example.com/reset-password#token=abc", 30, include_google_recovery=True
    )
    assert "google" in legacy_text.lower()

    db = SessionLocal()
    try:
        u_norm = User(
            full_name="Norm",
            email=f"norm.{uuid.uuid4().hex[:8]}@example.com",
            hashed_password=get_password_hash("StrongPass!2026"),
            is_active=True,
            password_reset_required=False,
        )
        u_leg = User(
            full_name="Legacy",
            email=f"leg.{uuid.uuid4().hex[:8]}@example.com",
            hashed_password=get_password_hash("StrongPass!2026"),
            is_active=True,
            password_reset_required=True,
        )
        db.add_all([u_norm, u_leg])
        db.commit()

        calls: list[tuple[str, bool]] = []

        def _cap(to_email, _url, *, include_google_recovery=False):
            calls.append((to_email, include_google_recovery))

        with patch.object(recovery_mod.email_service, "send_recovery_email", side_effect=_cap):
            recovery_service.request_password_reset(db, u_norm.email)
            recovery_service.request_password_reset(db, u_leg.email)

        assert (u_norm.email, False) in calls
        assert (u_leg.email, True) in calls
    finally:
        db.close()


if __name__ == "__main__":
    tests = [
        test_wave4b17_uses_isolated_database,
        test_unicode_email_normalization_lookups_registration_google_and_recovery,
        test_unicode_email_migration_detects_collision_and_rolls_back,
        test_chroma_persists_cleanup_intent_before_catalog_inspection,
        test_pending_deletions_endpoint_owner_scoped_and_hidden_from_normal_list,
        test_recovery_email_google_instructions_restricted_to_eligible_legacy_accounts,
    ]
    for fn in tests:
        fn()
        print(f"✓ {fn.__name__} PASSED")
    print(f"ALL {len(tests)} WAVE 4B-17 TESTS PASSED!")
