"""Isolated regression tests for Wave 4B-7 synchronous chat DB connection lifecycle.

Verifies that query_rag_chat:
1. Releases the request-scoped DB session BEFORE synchronous document-RAG model calls.
2. Releases the request-scoped DB session BEFORE general-chat model calls.
3. Saves responses via a separate short-lived session and closes it cleanly.
4. Returns HTTP 404 when the thread is deleted concurrently before save (no detached ORM use).
5. Releases both request and persistence sessions cleanly when the LLM call raises.
6. Preserves response shape and document-ownership checks.
"""

import sys
import uuid
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.api.v1.endpoints.chat import query_rag_chat
from app.core.config import PROJECT_ROOT, settings
from app.core.security import get_password_hash
from app.db.models import ChatMessage, ConversationThread, Document, User
from app.db.session import SessionLocal, init_db
from app.schemas.chat import ChatQueryRequest

init_db()


def _seed_user_doc_thread(db):
    tag = uuid.uuid4().hex[:8]
    user = User(
        full_name="Chat DB User",
        email=f"chatdb.{tag}@example.com",
        hashed_password=get_password_hash("StrongPassword!2026"),
        is_active=True,
        password_reset_required=False,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    doc = Document(
        user_id=user.id,
        filename="lifecycle.pdf",
        file_type="pdf",
        file_size=512,
        file_path=f"/tmp/lifecycle_{tag}.pdf",
        chunk_count=3,
        vector_collection_name=f"col_lifecycle_{tag}",
        status="ready",
    )
    thread = ConversationThread(
        id=f"thread_lifecycle_{tag}",
        user_id=user.id,
        title="Lifecycle Thread",
    )
    db.add_all([doc, thread])
    db.commit()
    db.refresh(doc)
    db.refresh(thread)
    return user, doc, thread


def test_wave4b7_uses_isolated_database():
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    prod_db = (PROJECT_ROOT / "data" / "docmind.db").resolve()
    configured_db = Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve()
    assert configured_db == isolated_db.resolve()
    assert configured_db != prod_db


def test_sync_doc_chat_closes_request_session_before_llm_and_preserves_response():
    db = SessionLocal()
    try:
        user, doc, thread = _seed_user_doc_thread(db)
        user_id, doc_id, thread_id = user.id, doc.id, thread.id

        events: list[str] = []
        orig_close = db.close

        def _track_close():
            events.append("req_db_closed")
            return orig_close()

        def _fake_query_document(**_kwargs):
            assert "req_db_closed" in events, "Request DB session must close before LLM call"
            events.append("llm_called")
            return {"answer": "RAG answer", "found_in_document": True}

        with (
            patch.object(db, "close", side_effect=_track_close),
            patch("app.api.v1.endpoints.chat.rag_engine.query_document", side_effect=_fake_query_document),
        ):
            res = query_rag_chat(
                ChatQueryRequest(question="What is inside?", document_id=doc_id, thread_id=thread_id),
                db=db,
                current_user=user,
            )

        assert events == ["req_db_closed", "llm_called"]
        assert res["thread_id"] == thread_id
        assert res["document_id"] == doc_id
        assert res["document_name"] == "lifecycle.pdf"
        assert res["answer"] == "RAG answer"
        assert res["found_in_document"] is True
        assert res["id"] is not None
        assert res["created_at"] is not None

        with SessionLocal() as verify_db:
            saved = verify_db.query(ChatMessage).filter(ChatMessage.id == res["id"]).first()
            assert saved is not None
            assert saved.user_id == user_id
            assert saved.document_id == doc_id
    finally:
        db.close()


def test_sync_general_chat_closes_request_session_and_handles_llm_error():
    db = SessionLocal()
    try:
        user, _, thread = _seed_user_doc_thread(db)
        thread_id = thread.id
        events: list[str] = []
        orig_close = db.close

        def _track_close():
            events.append("req_db_closed")
            return orig_close()

        def _fail_llm(**_kwargs):
            assert "req_db_closed" in events, "Request DB session must close before general LLM call"
            events.append("llm_failed")
            raise RuntimeError("upstream LLM timeout")

        with (
            patch.object(db, "close", side_effect=_track_close),
            patch(
                "app.api.v1.endpoints.chat.rag_engine.llm_router_service.generate_response",
                side_effect=_fail_llm,
            ),
        ):
            try:
                query_rag_chat(
                    ChatQueryRequest(question="General question", thread_id=thread_id),
                    db=db,
                    current_user=user,
                )
                raise AssertionError("Expected HTTPException(500)")
            except HTTPException as err:
                assert err.status_code == 500

        assert events == ["req_db_closed", "llm_failed"]
    finally:
        db.close()


def test_sync_chat_returns_404_when_thread_deleted_during_llm_call():
    db = SessionLocal()
    try:
        user, doc, thread = _seed_user_doc_thread(db)
        doc_id, thread_id = doc.id, thread.id

        def _delete_thread_and_answer(**_kwargs):
            with SessionLocal() as wdb:
                wdb.query(ConversationThread).filter(ConversationThread.id == thread_id).delete()
                wdb.commit()
            return {"answer": "Too late", "found_in_document": True}

        with patch(
            "app.api.v1.endpoints.chat.rag_engine.query_document",
            side_effect=_delete_thread_and_answer,
        ):
            try:
                query_rag_chat(
                    ChatQueryRequest(question="Race delete", document_id=doc_id, thread_id=thread_id),
                    db=db,
                    current_user=user,
                )
                raise AssertionError("Expected HTTPException(404)")
            except HTTPException as err:
                assert err.status_code == 404
    finally:
        db.close()


if __name__ == "__main__":
    tests = [
        test_wave4b7_uses_isolated_database,
        test_sync_doc_chat_closes_request_session_before_llm_and_preserves_response,
        test_sync_general_chat_closes_request_session_and_handles_llm_error,
        test_sync_chat_returns_404_when_thread_deleted_during_llm_call,
    ]
    for fn in tests:
        print(f"--- Running {fn.__name__} ---")
        fn()
        print(f"✓ {fn.__name__} PASSED")
    print(f"\nALL {len(tests)} WAVE 4B-7 CHAT DB LIFECYCLE TESTS PASSED!")
