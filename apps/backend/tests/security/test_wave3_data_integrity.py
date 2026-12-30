"""Regression tests for Wave 3 data integrity, upload reliability, and chat correctness.

Covers:
1. Upload filename collisions (UUID uniqueness, exclusive creation "xb", retries, oversized safety, isolation).
2. Failed document creation cleanup (pre-commit removal, post-commit refresh preservation, DB ref checks, OSError/FileNotFoundError safety).
3. Chat history ordering (newest 10 descending by created_at + id tie-breaker, reversed to chronological, tenant/thread isolation).
4. Full-name validation (reject empty/whitespace-only after trimming, preserve valid names and limits).
"""

import os
import re
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.orm import Session

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.api.v1.endpoints import documents as documents_endpoint
from app.core.config import PROJECT_ROOT, settings
from app.core.security import create_access_token, get_password_hash
from app.db.models import ChatMessage, ConversationThread, Document, User
from app.db.session import SessionLocal
from app.main import app
from app.schemas.auth import UserRegisterSchema
from app.services.chat_service import chat_service
from app.services.document_service import document_service

client = TestClient(app)


def _create_user(db: Session, prefix: str) -> tuple[User, str]:
    email = f"{prefix}_{uuid.uuid4().hex[:8]}@example.com"
    user = User(
        full_name=f"Wave3 {prefix}",
        email=email,
        hashed_password=get_password_hash("StrongPassword123!"),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user, create_access_token(subject=user.id)


def _auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _upload_file(token: str, filename: str, content: bytes):
    return client.post(
        "/api/v1/documents/upload",
        headers=_auth_headers(token),
        files={"file": (filename, content, "text/plain")},
    )


def _get_doc(db: Session, doc_id: int) -> Document | None:
    db.expire_all()
    return db.query(Document).filter(Document.id == doc_id).first()


def test_wave3_uses_isolated_database():
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    prod_db = (PROJECT_ROOT / "data" / "docmind.db").resolve()
    configured_db = Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve()
    assert configured_db == isolated_db.resolve()
    assert configured_db != prod_db


def test_same_second_identical_filenames_unique():
    db = SessionLocal()
    try:
        user, token = _create_user(db, "same_sec")
        fixed_ts = 1766500000.0
        with (
            patch("app.services.document_service.time.time", return_value=fixed_ts),
            patch.object(documents_endpoint, "ingest_document_task", lambda **kwargs: None),
        ):
            r1 = _upload_file(token, "report.txt", b"first upload content")
            r2 = _upload_file(token, "report.txt", b"second upload content")

        assert r1.status_code == 201, r1.text
        assert r2.status_code == 201, r2.text

        doc1 = _get_doc(db, r1.json()["document"]["id"])
        doc2 = _get_doc(db, r2.json()["document"]["id"])
        assert doc1 is not None and doc2 is not None
        assert doc1.file_path != doc2.file_path

        expected_user_dir = Path(documents_endpoint.UPLOAD_DIR, f"user_{user.id}").resolve()
        for doc, expected_bytes in ((doc1, b"first upload content"), (doc2, b"second upload content")):
            p = Path(doc.file_path).resolve()
            assert p.parent == expected_user_dir
            assert re.fullmatch(r"1766500000_[0-9a-f]{32}_report\.txt", p.name), p.name
            assert p.read_bytes() == expected_bytes
    finally:
        db.close()


def test_concurrent_same_name_uploads_preserved():
    db = SessionLocal()
    try:
        user, token = _create_user(db, "concurrent")
        fixed_ts = 1766500001.0
        payloads = [f"concurrent-payload-{i}-{uuid.uuid4().hex}".encode() for i in range(6)]

        def _do_upload(body: bytes):
            return body, _upload_file(token, "shared.txt", body)

        with (
            patch("app.services.document_service.time.time", return_value=fixed_ts),
            patch.object(documents_endpoint, "ingest_document_task", lambda **kwargs: None),
            ThreadPoolExecutor(max_workers=6) as pool,
        ):
            results = list(pool.map(_do_upload, payloads))

        seen_paths = set()
        expected_user_dir = Path(documents_endpoint.UPLOAD_DIR, f"user_{user.id}").resolve()
        for expected_bytes, resp in results:
            assert resp.status_code == 201, resp.text
            doc = _get_doc(db, resp.json()["document"]["id"])
            assert doc is not None
            assert doc.file_path not in seen_paths
            seen_paths.add(doc.file_path)
            p = Path(doc.file_path).resolve()
            assert p.parent == expected_user_dir
            assert p.read_bytes() == expected_bytes
        assert len(seen_paths) == len(payloads)
    finally:
        db.close()


def test_filename_collision_retry_and_exhaustion_preserve_existing():
    db = SessionLocal()
    try:
        user, token = _create_user(db, "collision")
        user_dir = Path(documents_endpoint.UPLOAD_DIR, f"user_{user.id}")
        user_dir.mkdir(parents=True, exist_ok=True)
        existing_name = "fixed_collision_name.txt"
        existing_path = user_dir / existing_name
        existing_path.write_bytes(b"pre-existing-safe-content")
        retry_name = f"retry_{uuid.uuid4().hex}_note.txt"

        with (
            patch.object(
                document_service,
                "sanitize_filename",
                side_effect=[existing_name, retry_name],
            ),
            patch.object(documents_endpoint, "ingest_document_task", lambda **kwargs: None),
        ):
            ok_resp = _upload_file(token, "note.txt", b"new-upload-content")

        assert ok_resp.status_code == 201, ok_resp.text
        assert existing_path.read_bytes() == b"pre-existing-safe-content"
        doc = _get_doc(db, ok_resp.json()["document"]["id"])
        assert doc is not None
        assert Path(doc.file_path).name == retry_name
        assert Path(doc.file_path).read_bytes() == b"new-upload-content"

        # Exhausting all retries must fail with 500 without touching the existing file
        with (
            patch.object(document_service, "sanitize_filename", return_value=existing_name),
            patch.object(documents_endpoint, "ingest_document_task", lambda **kwargs: None),
        ):
            fail_resp = _upload_file(token, "note.txt", b"should-not-overwrite")

        assert fail_resp.status_code == 500
        assert existing_path.read_bytes() == b"pre-existing-safe-content"
    finally:
        db.close()


def test_oversized_upload_cannot_delete_other_upload_file():
    db = SessionLocal()
    try:
        user, token = _create_user(db, "oversized")
        user_dir = Path(documents_endpoint.UPLOAD_DIR, f"user_{user.id}")
        fixed_ts = 1766500002.0

        with (
            patch("app.services.document_service.time.time", return_value=fixed_ts),
            patch.object(documents_endpoint, "ingest_document_task", lambda **kwargs: None),
        ):
            ok_resp = _upload_file(token, "report.txt", b"small valid file")
        assert ok_resp.status_code == 201, ok_resp.text
        valid_doc = _get_doc(db, ok_resp.json()["document"]["id"])
        assert valid_doc is not None
        valid_path = Path(valid_doc.file_path)
        assert valid_path.read_bytes() == b"small valid file"

        before_files = set(os.listdir(user_dir))
        fresh_name = f"1766500002_{uuid.uuid4().hex}_report.txt"

        # Force the first candidate to collide with the existing file, then allocate a fresh name
        with (
            patch.object(settings, "MAX_UPLOAD_SIZE_BYTES", 16),
            patch.object(
                document_service,
                "sanitize_filename",
                side_effect=[valid_path.name, fresh_name],
            ),
            patch.object(documents_endpoint, "ingest_document_task", lambda **kwargs: None),
        ):
            big_resp = _upload_file(token, "report.txt", b"X" * 1024)

        assert big_resp.status_code == 413, big_resp.text
        assert valid_path.exists()
        assert valid_path.read_bytes() == b"small valid file"
        assert set(os.listdir(user_dir)) == before_files
    finally:
        db.close()


def test_sanitize_filename_traversal_and_edge_cases():
    s1 = document_service.sanitize_filename("../../etc/passwd.txt", ".txt")
    s2 = document_service.sanitize_filename("../../etc/passwd.txt", ".txt")
    assert s1 != s2
    assert "/" not in s1 and "\\" not in s1 and ".." not in s1
    assert s1.endswith("_passwd.txt")

    s_special = document_service.sanitize_filename("!!!.txt", ".txt")
    assert re.fullmatch(r"\d+_[0-9a-f]{32}_upload\.txt", s_special), s_special

    s_spaces = document_service.sanitize_filename("my report (final).TXT", ".txt")
    assert s_spaces.endswith("_my_report_final.txt"), s_spaces

    s_long = document_service.sanitize_filename("a" * 300 + ".txt", ".txt")
    assert s_long.endswith(".txt")
    assert len(s_long.encode("utf-8")) < 200


def test_failure_before_commit_removes_uploaded_file():
    db = SessionLocal()
    try:
        user, token = _create_user(db, "fail_pre_commit")
        user_dir = Path(documents_endpoint.UPLOAD_DIR, f"user_{user.id}")
        user_dir.mkdir(parents=True, exist_ok=True)
        before_files = set(os.listdir(user_dir))
        doc_count_before = db.query(Document).filter(Document.user_id == user.id).count()

        real_commit = Session.commit

        def _failing_commit(self):
            if any(isinstance(obj, Document) and obj.user_id == user.id for obj in self.new):
                raise RuntimeError("simulated pre-commit failure")
            return real_commit(self)

        with (
            patch.object(Session, "commit", _failing_commit),
            patch.object(documents_endpoint, "ingest_document_task", lambda **kwargs: None),
        ):
            resp = _upload_file(token, "broken.txt", b"orphan-should-be-cleaned")

        assert resp.status_code == 500, resp.text
        assert db.query(Document).filter(Document.user_id == user.id).count() == doc_count_before
        assert set(os.listdir(user_dir)) == before_files
    finally:
        db.close()


def test_failure_after_commit_refresh_preserves_file_and_record():
    db = SessionLocal()
    try:
        user, token = _create_user(db, "fail_refresh")
        real_refresh = Session.refresh

        def _failing_refresh(self, instance, *args, **kwargs):
            if isinstance(instance, Document) and instance.user_id == user.id:
                raise RuntimeError("simulated post-commit refresh failure")
            return real_refresh(self, instance, *args, **kwargs)

        with (
            patch.object(Session, "refresh", _failing_refresh),
            patch.object(documents_endpoint, "ingest_document_task", lambda **kwargs: None),
        ):
            resp = _upload_file(token, "committed.txt", b"must-be-preserved")

        assert resp.status_code == 500, resp.text

        db.expire_all()
        docs = db.query(Document).filter(Document.user_id == user.id).all()
        assert len(docs) == 1
        assert docs[0].filename == "committed.txt"
        assert Path(docs[0].file_path).exists()
        assert Path(docs[0].file_path).read_bytes() == b"must-be-preserved"
    finally:
        db.close()


def test_ambiguous_commit_error_preserves_file_and_record():
    db = SessionLocal()
    try:
        user, token = _create_user(db, "ambiguous_commit")
        real_commit = Session.commit

        def _commit_then_raise(self):
            is_target = any(isinstance(obj, Document) and obj.user_id == user.id for obj in self.new)
            result = real_commit(self)
            if is_target:
                raise RuntimeError("connection lost after commit")
            return result

        with (
            patch.object(Session, "commit", _commit_then_raise),
            patch.object(documents_endpoint, "ingest_document_task", lambda **kwargs: None),
        ):
            resp = _upload_file(token, "ambiguous.txt", b"ambiguous-commit-bytes")

        assert resp.status_code == 500, resp.text
        db.expire_all()
        docs = db.query(Document).filter(Document.user_id == user.id).all()
        assert len(docs) == 1
        assert Path(docs[0].file_path).read_bytes() == b"ambiguous-commit-bytes"
    finally:
        db.close()


def test_cleanup_reference_checks_and_os_error_safety():
    db = SessionLocal()
    try:
        user, _ = _create_user(db, "cleanup_safety")
        user_dir = Path(documents_endpoint.UPLOAD_DIR, f"user_{user.id}")
        user_dir.mkdir(parents=True, exist_ok=True)

        referenced_file = user_dir / "ref.txt"
        referenced_file.write_bytes(b"referenced")
        other_file = user_dir / "col_ref.txt"
        other_file.write_bytes(b"collection-referenced")
        unreferenced_file = user_dir / "unref.txt"
        unreferenced_file.write_bytes(b"unreferenced")

        col_name = f"user_{user.id}_doc_ref_{uuid.uuid4().hex[:6]}"
        document_service.create_document(
            db=db,
            user_id=user.id,
            filename="ref.txt",
            file_type=".txt",
            file_size=10,
            file_path=str(referenced_file),
            vector_collection_name=col_name,
        )

        # Matched by file_path -> preserved
        assert document_service.safe_cleanup_uploaded_file(db, str(referenced_file)) is False
        assert referenced_file.exists()

        # Matched by collection_name -> preserved
        assert (
            document_service.safe_cleanup_uploaded_file(db, str(other_file), collection_name=col_name)
            is False
        )
        assert other_file.exists()

        # DB reference check failure -> fail safe, preserve file
        with patch.object(type(document_service), "is_file_referenced_in_db", side_effect=RuntimeError("db down")):
            assert document_service.safe_cleanup_uploaded_file(db, str(unreferenced_file)) is False
        assert unreferenced_file.exists()

        # OSError during os.remove -> handled safely
        with patch("app.services.document_service.os.remove", side_effect=OSError("permission denied")):
            assert document_service.safe_cleanup_uploaded_file(db, str(unreferenced_file)) is False
        assert unreferenced_file.exists()

        # Missing file -> FileNotFoundError handled safely
        missing = user_dir / "does_not_exist.txt"
        assert document_service.safe_cleanup_uploaded_file(db, str(missing)) is False

        # Truly unreferenced file -> deleted
        assert document_service.safe_cleanup_uploaded_file(db, str(unreferenced_file)) is True
        assert not unreferenced_file.exists()
    finally:
        db.close()


def test_retry_after_failure_does_not_delete_other_document_file():
    db = SessionLocal()
    try:
        user, token = _create_user(db, "retry_isolation")
        with patch.object(documents_endpoint, "ingest_document_task", lambda **kwargs: None):
            r_ok = _upload_file(token, "doc.txt", b"keeper-content")
        assert r_ok.status_code == 201, r_ok.text
        keeper = _get_doc(db, r_ok.json()["document"]["id"])
        assert keeper is not None
        keeper_path = Path(keeper.file_path)

        # Collide on first candidate with keeper, allocate unique second candidate, then fail before commit
        retry_name = f"retry_fail_{uuid.uuid4().hex}_doc.txt"
        real_commit = Session.commit

        def _fail_new_doc(self):
            if any(
                isinstance(obj, Document) and obj.user_id == user.id and obj.file_path.endswith(retry_name)
                for obj in self.new
            ):
                raise RuntimeError("transient db failure")
            return real_commit(self)

        with (
            patch.object(
                document_service,
                "sanitize_filename",
                side_effect=[keeper_path.name, retry_name],
            ),
            patch.object(Session, "commit", _fail_new_doc),
            patch.object(documents_endpoint, "ingest_document_task", lambda **kwargs: None),
        ):
            r_fail = _upload_file(token, "doc.txt", b"failed-retry-content")

        assert r_fail.status_code == 500, r_fail.text
        assert keeper_path.exists()
        assert keeper_path.read_bytes() == b"keeper-content"
        assert not (keeper_path.parent / retry_name).exists()
        assert db.query(Document).filter(Document.user_id == user.id).count() == 1
    finally:
        db.close()


def test_successful_upload_unchanged():
    db = SessionLocal()
    try:
        user, token = _create_user(db, "happy_upload")
        recorded_tasks = []

        def _capture_task(**kwargs):
            recorded_tasks.append(kwargs)

        with patch.object(documents_endpoint, "ingest_document_task", _capture_task):
            resp = _upload_file(token, "hello.txt", b"hello world")

        assert resp.status_code == 201, resp.text
        payload = resp.json()
        assert payload["message"] == "Document uploaded and processing started."
        doc_payload = payload["document"]
        assert doc_payload["filename"] == "hello.txt"
        assert doc_payload["file_size"] == 11
        assert doc_payload["status"] == "processing"
        assert doc_payload["vector_collection"].startswith(f"user_{user.id}_doc_")
        assert len(recorded_tasks) == 1
        assert recorded_tasks[0]["doc_id"] == doc_payload["id"]
        assert Path(recorded_tasks[0]["file_path"]).read_bytes() == b"hello world"
    finally:
        db.close()


def test_chat_history_returns_newest_10_in_chronological_order():
    db = SessionLocal()
    try:
        user, _ = _create_user(db, "chat_order")
        thread = chat_service.create_thread(db, user.id, "12-message thread")
        base_time = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc).replace(tzinfo=None)

        for i in range(1, 13):
            msg = ChatMessage(
                thread_id=thread.id,
                user_id=user.id,
                question=f"Q{i}",
                answer=f"A{i}",
                model_used="test-model",
                created_at=base_time + timedelta(seconds=i),
            )
            db.add(msg)
        db.commit()

        _, resolved_thread, history = chat_service.resolve_chat_context(
            db=db,
            user_id=user.id,
            document_id=None,
            thread_id=thread.id,
            question_text="Q13",
        )
        assert resolved_thread.id == thread.id

        expected = []
        for i in range(3, 13):
            expected.append({"role": "user", "content": f"Q{i}"})
            expected.append({"role": "assistant", "content": f"A{i}"})
        assert history == expected
    finally:
        db.close()


def test_chat_history_identical_timestamps_deterministic_tiebreak():
    db = SessionLocal()
    try:
        user, _ = _create_user(db, "chat_tie")
        thread = chat_service.create_thread(db, user.id, "same-timestamp thread")
        same_time = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc).replace(tzinfo=None)

        for i in range(1, 13):
            msg = ChatMessage(
                thread_id=thread.id,
                user_id=user.id,
                question=f"TQ{i}",
                answer=f"TA{i}",
                model_used="test-model",
                created_at=same_time,
            )
            db.add(msg)
            db.flush()  # Guarantee ascending IDs 1..12
        db.commit()

        _, _, history = chat_service.resolve_chat_context(
            db=db,
            user_id=user.id,
            document_id=None,
            thread_id=thread.id,
            question_text="TQ13",
        )
        expected = []
        for i in range(3, 13):
            expected.append({"role": "user", "content": f"TQ{i}"})
            expected.append({"role": "assistant", "content": f"TA{i}"})
        assert history == expected
    finally:
        db.close()


def test_chat_history_isolates_other_users_messages():
    db = SessionLocal()
    try:
        user_a, _ = _create_user(db, "chat_user_a")
        user_b, _ = _create_user(db, "chat_user_b")
        thread_a = chat_service.create_thread(db, user_a.id, "User A private thread")
        base_time = datetime(2026, 12, 1, 13, 0, 0, tzinfo=timezone.utc).replace(tzinfo=None)

        db.add(
            ChatMessage(
                thread_id=thread_a.id,
                user_id=user_a.id,
                question="A secret Q",
                answer="A secret A",
                model_used="test-model",
                created_at=base_time,
            )
        )
        # Simulate a rogue/corrupted row owned by User B attached to User A's thread_id
        db.add(
            ChatMessage(
                thread_id=thread_a.id,
                user_id=user_b.id,
                question="B injected Q",
                answer="B injected A",
                model_used="test-model",
                created_at=base_time + timedelta(seconds=1),
            )
        )
        db.commit()

        _, resolved_a, history_a = chat_service.resolve_chat_context(
            db=db,
            user_id=user_a.id,
            document_id=None,
            thread_id=thread_a.id,
            question_text="follow-up",
        )
        assert resolved_a.id == thread_a.id
        assert history_a == [
            {"role": "user", "content": "A secret Q"},
            {"role": "assistant", "content": "A secret A"},
        ]

        # User B requesting User A's thread_id must get a new empty thread, never User A's history
        _, resolved_b, history_b = chat_service.resolve_chat_context(
            db=db,
            user_id=user_b.id,
            document_id=None,
            thread_id=thread_a.id,
            question_text="probe",
        )
        assert resolved_b.id != thread_a.id
        assert resolved_b.user_id == user_b.id
        assert history_b == []
    finally:
        db.close()


def test_full_name_validation_rejects_whitespace_and_trims():
    for bad_name in ("", " ", "   ", "\t\n\r  "):
        try:
            UserRegisterSchema(
                full_name=bad_name,
                email=f"bad_{uuid.uuid4().hex[:6]}@example.com",
                password="StrongPassword123!",
            )
            raise AssertionError(f"Expected ValidationError for full_name={bad_name!r}")
        except ValidationError:
            pass

    # Valid trimmed name and max boundary
    parsed = UserRegisterSchema(
        full_name="  Ada Lovelace  ",
        email="ada@example.com",
        password="StrongPassword123!",
    )
    assert parsed.full_name == "Ada Lovelace"

    exact_100 = " " + ("A" * 100) + " "
    assert len(
        UserRegisterSchema(
            full_name=exact_100,
            email="max@example.com",
            password="StrongPassword123!",
        ).full_name
    ) == 100

    try:
        UserRegisterSchema(
            full_name="A" * 101,
            email="over@example.com",
            password="StrongPassword123!",
        )
        raise AssertionError("Expected ValidationError for 101-char full_name")
    except ValidationError:
        pass

    # API endpoint checks
    r_bad = client.post(
        "/api/v1/auth/register",
        json={
            "full_name": "   \t  ",
            "email": f"ws_{uuid.uuid4().hex[:6]}@example.com",
            "password": "StrongPassword123!",
        },
    )
    assert r_bad.status_code == 422, r_bad.text

    r_ok = client.post(
        "/api/v1/auth/register",
        json={
            "full_name": "  Grace Hopper  ",
            "email": f"grace_{uuid.uuid4().hex[:6]}@example.com",
            "password": "StrongPassword123!",
        },
    )
    assert r_ok.status_code == 201, r_ok.text
    assert r_ok.json()["user"]["full_name"] == "Grace Hopper"


if __name__ == "__main__":
    tests = [
        test_wave3_uses_isolated_database,
        test_same_second_identical_filenames_unique,
        test_concurrent_same_name_uploads_preserved,
        test_filename_collision_retry_and_exhaustion_preserve_existing,
        test_oversized_upload_cannot_delete_other_upload_file,
        test_sanitize_filename_traversal_and_edge_cases,
        test_failure_before_commit_removes_uploaded_file,
        test_failure_after_commit_refresh_preserves_file_and_record,
        test_ambiguous_commit_error_preserves_file_and_record,
        test_cleanup_reference_checks_and_os_error_safety,
        test_retry_after_failure_does_not_delete_other_document_file,
        test_successful_upload_unchanged,
        test_chat_history_returns_newest_10_in_chronological_order,
        test_chat_history_identical_timestamps_deterministic_tiebreak,
        test_chat_history_isolates_other_users_messages,
        test_full_name_validation_rejects_whitespace_and_trims,
    ]
    for fn in tests:
        print(f"--- Running {fn.__name__} ---")
        fn()
        print(f"✓ {fn.__name__} PASSED")
    print(f"\nALL {len(tests)} WAVE 3 REGRESSION TESTS PASSED!")
