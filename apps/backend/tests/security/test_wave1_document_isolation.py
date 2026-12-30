"""Regression tests for Wave 1 multi-tenant document isolation, leases, and two-phase deletion.

Covers:
1. Active ingestion lease blocks deletion (409 Conflict).
2. Expired lease permits safe recovery (DELETE succeeds & on-read/startup reconciliation transitions to failed).
3. Heartbeat renews an active lease via an independent short-lived DB session.
4. Stale job tokens cannot update records or delete newer attempts' collections.
5. Deletion commits persistent 'deleting' tombstone before external cleanup runs.
6. os.remove failure leaves a retryable 'deleting' record hidden from normal reads/chat.
7. Database finalization failure leaves a retryable 'deleting' record (never restored to 'ready').
8. Repeated deletion retries succeed cleanly once transient failure clears.
9. Worker completion after deletion claimed ('deleting') cannot restore 'ready'.
10. Cache and vector cleanup are idempotent.
11. Multiple worker attempts cannot overwrite each other's results.
12. Existing database rows survive additive idempotent lease-column migration.
13. Stale worker success/failure after delete & numeric ID reuse never leaks across tenants.
14. Cross-user filename never exposed in chat history, stream, or sync query.
15. Zero indexed chunks never results in status == 'ready'.

All absent-file fixtures use per-test TemporaryDirectory paths (never fixed /tmp files).
"""

import os
import sys
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.core.config import PROJECT_ROOT, settings
from app.core.constants import (
    DOCUMENT_STATUS_DELETING,
    DOCUMENT_STATUS_FAILED,
    DOCUMENT_STATUS_PROCESSING,
    DOCUMENT_STATUS_READY,
)
from app.core.security import create_access_token, get_password_hash
from app.db.models import ChatMessage, ConversationThread, Document, User
from app.db.session import SessionLocal, engine, ensure_documents_lease_columns
from app.main import app
from app.rag.retrieval.retriever import document_retriever
from app.rag.vectorstore.chroma import vector_store_service
from app.services.document_service import (
    INGESTION_LEASE_DURATION,
    document_service,
    normalize_utc_naive,
    utc_now_naive,
)
from app.workers.ingestion_worker import (
    _LeaseHeartbeat,
    ingest_document_task,
    reconcile_stale_processing_documents,
    renew_ingestion_lease,
)

client = TestClient(app)


def _create_user(db, prefix: str) -> tuple[User, str]:
    email = f"{prefix}_{uuid.uuid4().hex[:8]}@example.com"
    user = User(
        full_name=f"Wave1 {prefix}",
        email=email,
        hashed_password=get_password_hash("StrongPassword123!"),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user, create_access_token(subject=user.id)


def _create_doc(
    db,
    user_id: int,
    filename: str,
    file_path: str,
    status: str = DOCUMENT_STATUS_PROCESSING,
    doc_id: int | None = None,
    collection_name: str | None = None,
    summary: str | None = None,
    job_token: str | None = None,
    lease_expires_at: datetime | None = None,
    uploaded_at: datetime | None = None,
) -> Document:
    col_name = collection_name or f"user_{user_id}_wave1_{uuid.uuid4().hex[:8]}"
    kwargs = dict(
        user_id=user_id,
        filename=filename,
        file_type=".txt",
        file_size=128,
        file_path=file_path,
        chunk_count=0,
        vector_collection_name=col_name,
        status=status,
        summary=summary,
        ingestion_job_token=job_token,
        lease_expires_at=lease_expires_at,
    )
    if doc_id is not None:
        kwargs["id"] = doc_id
    if uploaded_at is not None:
        kwargs["uploaded_at"] = uploaded_at
    doc = Document(**kwargs)
    db.add(doc)
    db.commit()
    db.refresh(doc)
    return doc


def _safe_cleanup(user_ids: list[int], collection_names: list[str]) -> None:
    db = SessionLocal()
    try:
        for col in collection_names:
            vector_store_service.delete_collection(col)
            document_retriever.purge_cache(col)
        for uid in user_ids:
            user = db.query(User).filter(User.id == uid).first()
            if user:
                db.delete(user)
        db.commit()
    finally:
        db.close()


def test_stale_worker_success_after_delete_and_id_reuse():
    """Stale worker completing after delete & ID reuse cleans only its own collection and preserves User B."""
    with tempfile.TemporaryDirectory() as tmpdir:
        path_a = os.path.join(tmpdir, "user_a_secret.txt")
        Path(path_a).write_text("--- [Page 1] ---\nUser A confidential merger plans and acquisition budget details.")
        absent_b = os.path.join(tmpdir, "user_b_private.txt")

        db = SessionLocal()
        user_a, _ = _create_user(db, "stale_ok_a")
        user_b, _ = _create_user(db, "stale_ok_b")
        user_a_id, user_b_id = user_a.id, user_b.id
        cols: list[str] = []
        try:
            doc_a = _create_doc(db, user_a_id, "user_a_secret.txt", path_a, status=DOCUMENT_STATUS_PROCESSING)
            reused_id = doc_a.id
            col_a = doc_a.vector_collection_name
            col_b = f"user_{user_b_id}_reused_{uuid.uuid4().hex[:8]}"
            cols.extend([col_a, col_b])

            document_retriever._search_cache[f"{col_a}:overview:4"] = [{"text": "stale chunk"}]
            document_retriever._search_cache[f"{col_b}:overview:4"] = [{"text": "user b chunk"}]

            def delete_a_and_reuse_for_b(**_kwargs):
                swap_db = SessionLocal()
                try:
                    old = swap_db.query(Document).filter(Document.id == reused_id).first()
                    swap_db.delete(old)
                    swap_db.commit()
                    _create_doc(
                        swap_db,
                        user_b_id,
                        "user_b_private.txt",
                        absent_b,
                        status=DOCUMENT_STATUS_PROCESSING,
                        doc_id=reused_id,
                        collection_name=col_b,
                        summary="User B original summary",
                    )
                finally:
                    swap_db.close()
                return {"document_name": "user_a_secret.txt", "summary": "USER_A_SECRET_SUMMARY_LEAK"}

            with patch(
                "app.workers.ingestion_worker.rag_engine.generate_auto_summary",
                side_effect=delete_a_and_reuse_for_b,
            ):
                ingest_document_task(
                    doc_id=reused_id,
                    file_path=path_a,
                    user_id=user_a_id,
                    collection_name=col_a,
                    filename="user_a_secret.txt",
                    ext=".txt",
                    file_size=128,
                )

            db.expire_all()
            doc_b = db.query(Document).filter(Document.id == reused_id).first()
            assert doc_b is not None
            assert doc_b.user_id == user_b_id
            assert doc_b.vector_collection_name == col_b
            assert doc_b.status == DOCUMENT_STATUS_PROCESSING
            assert doc_b.summary == "User B original summary"
            assert doc_b.chunk_count == 0
            assert vector_store_service.count_vectors(col_a) == 0
            assert not any(k.startswith(f"{col_a}:") for k in document_retriever._search_cache)
            assert f"{col_b}:overview:4" in document_retriever._search_cache
        finally:
            db.close()
            _safe_cleanup([user_a_id, user_b_id], cols)


def test_stale_worker_failure_after_delete_and_id_reuse():
    """Stale worker failure after delete & ID reuse never marks User B's reused record failed."""
    with tempfile.TemporaryDirectory() as tmpdir:
        path_a = os.path.join(tmpdir, "a_fail.txt")
        Path(path_a).write_text("--- [Page 1] ---\nUser A document content that fails during summary step.")
        absent_b = os.path.join(tmpdir, "b_healthy.txt")

        db = SessionLocal()
        user_a, _ = _create_user(db, "stale_fail_a")
        user_b, _ = _create_user(db, "stale_fail_b")
        user_a_id, user_b_id = user_a.id, user_b.id
        cols: list[str] = []
        try:
            doc_a = _create_doc(db, user_a_id, "a_fail.txt", path_a, status=DOCUMENT_STATUS_PROCESSING)
            reused_id = doc_a.id
            col_a = doc_a.vector_collection_name
            col_b = f"user_{user_b_id}_reused_{uuid.uuid4().hex[:8]}"
            cols.extend([col_a, col_b])

            def delete_and_fail(**_kwargs):
                swap_db = SessionLocal()
                try:
                    old = swap_db.query(Document).filter(Document.id == reused_id).first()
                    swap_db.delete(old)
                    swap_db.commit()
                    _create_doc(
                        swap_db,
                        user_b_id,
                        "b_healthy.txt",
                        absent_b,
                        status=DOCUMENT_STATUS_READY,
                        doc_id=reused_id,
                        collection_name=col_b,
                        summary="User B healthy summary",
                    )
                finally:
                    swap_db.close()
                raise RuntimeError("USER_A_INTERNAL_FAILURE")

            with patch(
                "app.workers.ingestion_worker.rag_engine.generate_auto_summary",
                side_effect=delete_and_fail,
            ):
                ingest_document_task(
                    doc_id=reused_id,
                    file_path=path_a,
                    user_id=user_a_id,
                    collection_name=col_a,
                    filename="a_fail.txt",
                    ext=".txt",
                    file_size=128,
                )

            db.expire_all()
            doc_b = db.query(Document).filter(Document.id == reused_id).first()
            assert doc_b is not None
            assert doc_b.user_id == user_b_id
            assert doc_b.status == DOCUMENT_STATUS_READY
            assert doc_b.error_message is None
            assert doc_b.summary == "User B healthy summary"
            assert vector_store_service.count_vectors(col_a) == 0
        finally:
            db.close()
            _safe_cleanup([user_a_id, user_b_id], cols)


def test_cross_user_filename_hidden_in_chat_history():
    """GET /chat/threads/{id}/messages never exposes another user's filename on a reused ID."""
    with tempfile.TemporaryDirectory() as tmpdir:
        absent_b = os.path.join(tmpdir, "b.pdf")
        db = SessionLocal()
        user_a, token_a = _create_user(db, "hist_a")
        user_b, _ = _create_user(db, "hist_b")
        user_a_id, user_b_id = user_a.id, user_b.id
        cols: list[str] = []
        try:
            doc_b = _create_doc(
                db, user_b_id, "TOP_SECRET_USER_B_ACQUISITION.pdf", absent_b, status=DOCUMENT_STATUS_READY
            )
            cols.append(doc_b.vector_collection_name)

            thread_a = ConversationThread(
                id=f"thread_w1_{uuid.uuid4().hex[:8]}",
                user_id=user_a_id,
                title="User A Thread",
            )
            db.add(thread_a)
            db.commit()

            msg = ChatMessage(
                thread_id=thread_a.id,
                user_id=user_a_id,
                document_id=doc_b.id,
                question="Old question",
                answer="Old answer",
                model_used="claude-sonnet-5",
            )
            db.add(msg)
            db.commit()

            resp = client.get(
                f"/api/v1/chat/threads/{thread_a.id}/messages",
                headers={"Authorization": f"Bearer {token_a}"},
            )
            assert resp.status_code == 200, resp.text
            items = resp.json()
            assert len(items) == 1
            assert items[0]["document_name"] is None
            assert items[0]["document_id"] is None
            assert "TOP_SECRET_USER_B_ACQUISITION" not in resp.text
        finally:
            db.close()
            _safe_cleanup([user_a_id, user_b_id], cols)


def test_stream_and_sync_chat_after_doc_deleted_and_id_reused():
    """Both /chat/stream and /chat/query revalidate ownership before saving ChatMessage."""
    with tempfile.TemporaryDirectory() as tmpdir:
        absent_a = os.path.join(tmpdir, "a.txt")
        absent_b = os.path.join(tmpdir, "b.pdf")
        db = SessionLocal()
        user_a, token_a = _create_user(db, "chat_reuse_a")
        user_b, _ = _create_user(db, "chat_reuse_b")
        user_a_id, user_b_id = user_a.id, user_b.id
        cols: list[str] = []
        try:
            # --- Stream case ---
            doc_a = _create_doc(db, user_a_id, "user_a_doc.txt", absent_a, status=DOCUMENT_STATUS_READY)
            reused_id = doc_a.id
            col_b = f"user_{user_b_id}_stream_{uuid.uuid4().hex[:8]}"
            cols.extend([doc_a.vector_collection_name, col_b])
            thread_s = ConversationThread(
                id=f"thread_stream_{uuid.uuid4().hex[:8]}", user_id=user_a_id, title="Stream"
            )
            db.add(thread_s)
            db.commit()

            def swap_and_stream(**_kwargs):
                swap_db = SessionLocal()
                try:
                    old = swap_db.query(Document).filter(Document.id == reused_id).first()
                    swap_db.delete(old)
                    swap_db.commit()
                    _create_doc(
                        swap_db, user_b_id, "USER_B_STREAM_SECRET.pdf", absent_b,
                        status=DOCUMENT_STATUS_READY, doc_id=reused_id, collection_name=col_b,
                    )
                finally:
                    swap_db.close()
                yield "Streamed answer."

            with patch("app.api.v1.endpoints.chat.rag_engine.query_document_stream", side_effect=swap_and_stream):
                resp = client.post(
                    "/api/v1/chat/stream",
                    headers={"Authorization": f"Bearer {token_a}"},
                    json={"thread_id": thread_s.id, "document_id": reused_id, "question": "Summarize"},
                )
                assert resp.status_code == 200, resp.text
                assert '"type": "done"' in resp.text

            hist = client.get(
                f"/api/v1/chat/threads/{thread_s.id}/messages",
                headers={"Authorization": f"Bearer {token_a}"},
            )
            assert hist.status_code == 200
            assert hist.json()[0]["document_id"] is None
            assert hist.json()[0]["document_name"] is None
            assert "USER_B_STREAM_SECRET" not in hist.text

            # --- Sync query case ---
            doc_a2 = _create_doc(db, user_a_id, "user_a_sync.txt", absent_a, status=DOCUMENT_STATUS_READY)
            reused_id2 = doc_a2.id
            col_b2 = f"user_{user_b_id}_sync_{uuid.uuid4().hex[:8]}"
            cols.extend([doc_a2.vector_collection_name, col_b2])
            thread_q = ConversationThread(
                id=f"thread_sync_{uuid.uuid4().hex[:8]}", user_id=user_a_id, title="Sync"
            )
            db.add(thread_q)
            db.commit()

            def swap_and_query(**_kwargs):
                swap_db = SessionLocal()
                try:
                    old = swap_db.query(Document).filter(Document.id == reused_id2).first()
                    swap_db.delete(old)
                    swap_db.commit()
                    _create_doc(
                        swap_db, user_b_id, "USER_B_SYNC_SECRET.pdf", absent_b,
                        status=DOCUMENT_STATUS_READY, doc_id=reused_id2, collection_name=col_b2,
                    )
                finally:
                    swap_db.close()
                return {"answer": "Sync answer.", "found_in_document": True}

            with patch("app.api.v1.endpoints.chat.rag_engine.query_document", side_effect=swap_and_query):
                resp_q = client.post(
                    "/api/v1/chat/query",
                    headers={"Authorization": f"Bearer {token_a}"},
                    json={"thread_id": thread_q.id, "document_id": reused_id2, "question": "Summarize"},
                )
                assert resp_q.status_code == 200, resp_q.text

            hist_q = client.get(
                f"/api/v1/chat/threads/{thread_q.id}/messages",
                headers={"Authorization": f"Bearer {token_a}"},
            )
            assert hist_q.status_code == 200
            assert hist_q.json()[0]["document_id"] is None
            assert hist_q.json()[0]["document_name"] is None
            assert "USER_B_SYNC_SECRET" not in hist_q.text
        finally:
            db.close()
            _safe_cleanup([user_a_id, user_b_id], cols)


def test_active_lease_blocks_delete_and_expired_lease_recovers():
    """Active lease returns 409; expired lease permits deletion & on-read/startup recovery."""
    with tempfile.TemporaryDirectory() as tmpdir:
        absent1 = os.path.join(tmpdir, "active.txt")
        absent2 = os.path.join(tmpdir, "expired_del.txt")
        absent3 = os.path.join(tmpdir, "expired_read.txt")
        absent4 = os.path.join(tmpdir, "expired_startup.txt")

        db = SessionLocal()
        user_a, token_a = _create_user(db, "lease_ops")
        user_a_id = user_a.id
        cols: list[str] = []
        try:
            future_exp = utc_now_naive() + timedelta(minutes=4)
            past_exp = utc_now_naive() - timedelta(minutes=1)

            doc_active = _create_doc(
                db, user_a_id, "active.txt", absent1, status=DOCUMENT_STATUS_PROCESSING,
                job_token="tok-active", lease_expires_at=future_exp,
            )
            doc_active_id = doc_active.id
            cols.append(doc_active.vector_collection_name)

            # Active lease -> 409 Conflict
            resp_409 = client.delete(
                f"/api/v1/documents/{doc_active_id}",
                headers={"Authorization": f"Bearer {token_a}"},
            )
            assert resp_409.status_code == 409, resp_409.text

            # Expired lease -> DELETE succeeds (200)
            doc_exp_del = _create_doc(
                db, user_a_id, "expired_del.txt", absent2, status=DOCUMENT_STATUS_PROCESSING,
                job_token="tok-old-1", lease_expires_at=past_exp,
            )
            doc_exp_del_id = doc_exp_del.id
            cols.append(doc_exp_del.vector_collection_name)
            resp_200 = client.delete(
                f"/api/v1/documents/{doc_exp_del_id}",
                headers={"Authorization": f"Bearer {token_a}"},
            )
            assert resp_200.status_code == 200, resp_200.text

            # Expired lease -> GET /status/{id} transitions to failed without restart
            doc_exp_read = _create_doc(
                db, user_a_id, "expired_read.txt", absent3, status=DOCUMENT_STATUS_PROCESSING,
                job_token="tok-old-2", lease_expires_at=past_exp,
            )
            doc_exp_read_id = doc_exp_read.id
            cols.append(doc_exp_read.vector_collection_name)
            status_resp = client.get(
                f"/api/v1/documents/status/{doc_exp_read_id}",
                headers={"Authorization": f"Bearer {token_a}"},
            )
            assert status_resp.status_code == 200, status_resp.text
            assert status_resp.json()["status"] == DOCUMENT_STATUS_FAILED

            # Expired lease -> startup reconciliation marks failed
            doc_exp_boot = _create_doc(
                db, user_a_id, "expired_startup.txt", absent4, status=DOCUMENT_STATUS_PROCESSING,
                job_token="tok-old-3", lease_expires_at=past_exp,
            )
            doc_exp_boot_id = doc_exp_boot.id
            cols.append(doc_exp_boot.vector_collection_name)
            assert reconcile_stale_processing_documents() >= 1
            db.expire_all()
            assert db.query(Document).filter(Document.id == doc_exp_boot_id).first().status == DOCUMENT_STATUS_FAILED
            # Active doc remains untouched!
            assert db.query(Document).filter(Document.id == doc_active_id).first().status == DOCUMENT_STATUS_PROCESSING
        finally:
            db.close()
            _safe_cleanup([user_a_id], cols)


def test_heartbeat_renews_active_lease_and_stops_on_mismatch():
    """Heartbeat renews lease_expires_at using an independent session and stops if token changes."""
    with tempfile.TemporaryDirectory() as tmpdir:
        absent = os.path.join(tmpdir, "hb.txt")
        db = SessionLocal()
        user_a, _ = _create_user(db, "hb_user")
        user_a_id = user_a.id
        cols: list[str] = []
        try:
            initial_exp = utc_now_naive() + timedelta(seconds=10)
            doc = _create_doc(
                db, user_a_id, "hb.txt", absent, status=DOCUMENT_STATUS_PROCESSING,
                job_token="tok-hb-1", lease_expires_at=initial_exp,
            )
            doc_id = doc.id
            col = doc.vector_collection_name
            cols.append(col)

            assert renew_ingestion_lease(doc_id, user_a_id, col, "tok-hb-1") is True
            db.expire_all()
            renewed_exp = normalize_utc_naive(
                db.query(Document).filter(Document.id == doc_id).first().lease_expires_at
            )
            assert renewed_exp > initial_exp + timedelta(seconds=30)

            # Wrong job token cannot renew
            assert renew_ingestion_lease(doc_id, user_a_id, col, "tok-wrong") is False

            # Periodic thread detects lost token and sets hb.lost = True
            with _LeaseHeartbeat(doc_id, user_a_id, col, "tok-wrong", interval_seconds=0.05) as hb:
                time.sleep(0.2)
            assert hb.lost is True
        finally:
            db.close()
            _safe_cleanup([user_a_id], cols)


def test_two_phase_delete_tombstone_and_retryable_failures():
    """DELETE commits 'deleting' before cleanup; os.remove/commit failures stay retryable 'deleting'."""
    with tempfile.TemporaryDirectory() as tmpdir:
        real_file = os.path.join(tmpdir, "tombstone.txt")
        Path(real_file).write_text("Delete me safely.")

        db = SessionLocal()
        user_a, token_a = _create_user(db, "two_phase")
        user_a_id = user_a.id
        cols: list[str] = []
        try:
            doc = _create_doc(db, user_a_id, "tombstone.txt", real_file, status=DOCUMENT_STATUS_READY)
            doc_id = doc.id
            col = doc.vector_collection_name
            cols.append(col)
            document_retriever._search_cache[f"{col}:q:4"] = [{"text": "cached"}]

            observed_status_during_cleanup: list[str] = []
            original_del_col = vector_store_service.delete_collection

            def spy_del_col(name: str) -> bool:
                check_db = SessionLocal()
                try:
                    row = check_db.query(Document).filter(Document.id == doc_id).first()
                    observed_status_during_cleanup.append(row.status if row else "missing")
                finally:
                    check_db.close()
                return original_del_col(name)

            # 1. os.remove failure leaves persistent 'deleting' tombstone (NOT 'ready')
            with patch(
                "app.services.document_service.vector_store_service.delete_collection",
                side_effect=spy_del_col,
            ), patch(
                "app.services.document_service.os.remove",
                side_effect=PermissionError("disk busy"),
            ):
                resp_err = client.delete(
                    f"/api/v1/documents/{doc_id}",
                    headers={"Authorization": f"Bearer {token_a}"},
                )
                assert resp_err.status_code == 500, resp_err.text

            # Phase 1 committed 'deleting' before Phase 2 called delete_collection
            assert observed_status_during_cleanup == [DOCUMENT_STATUS_DELETING]
            db.expire_all()
            row = db.query(Document).filter(Document.id == doc_id).first()
            assert row is not None and row.status == DOCUMENT_STATUS_DELETING

            # Hidden from listing, status, and chat retrieval
            assert all(d["id"] != doc_id for d in client.get("/api/v1/documents", headers={"Authorization": f"Bearer {token_a}"}).json())
            assert client.get(f"/api/v1/documents/status/{doc_id}", headers={"Authorization": f"Bearer {token_a}"}).status_code == 404
            assert client.post(
                "/api/v1/chat/query",
                headers={"Authorization": f"Bearer {token_a}"},
                json={"document_id": doc_id, "question": "hello"},
            ).status_code == 404
            assert not any(k.startswith(f"{col}:") for k in document_retriever._search_cache)

            # 2. DB finalization commit failure preserves 'deleting' tombstone
            real_commit = db.commit
            commit_calls = {"n": 0}

            def fail_final_commit():
                commit_calls["n"] += 1
                if commit_calls["n"] >= 2:
                    raise RuntimeError("simulated commit failure")
                return real_commit()

            with patch.object(db, "commit", side_effect=fail_final_commit):
                try:
                    document_service.delete_document(db, row)
                    assert False, "Expected RuntimeError on finalization commit failure"
                except RuntimeError as exc:
                    assert "finalize deletion" in str(exc)

            check_db = SessionLocal()
            try:
                still_deleting = check_db.query(Document).filter(Document.id == doc_id).first()
                assert still_deleting is not None and still_deleting.status == DOCUMENT_STATUS_DELETING
            finally:
                check_db.close()

            # 3. Retry succeeds cleanly (idempotent vector/cache/file cleanup!)
            resp_ok = client.delete(
                f"/api/v1/documents/{doc_id}",
                headers={"Authorization": f"Bearer {token_a}"},
            )
            assert resp_ok.status_code == 200, resp_ok.text
            assert not os.path.exists(real_file)
            assert vector_store_service.delete_collection(col) is True
            document_retriever.purge_cache(col)

            db.expire_all()
            assert db.query(Document).filter(Document.id == doc_id).first() is None
        finally:
            db.close()
            _safe_cleanup([user_a_id], cols)


def test_worker_cannot_restore_deleting_or_overwrite_newer_job_token():
    """Stale worker cannot publish over 'deleting' or overwrite/wipe a newer worker attempt."""
    with tempfile.TemporaryDirectory() as tmpdir:
        doc_path = os.path.join(tmpdir, "multi_attempt.txt")
        Path(doc_path).write_text("--- [Page 1] ---\nContent for competing worker attempts.")

        db = SessionLocal()
        user_a, _ = _create_user(db, "compete")
        user_a_id = user_a.id
        cols: list[str] = []
        try:
            # Case A: Deletion claimed mid-ingestion -> worker cannot restore 'ready'
            doc_del = _create_doc(db, user_a_id, "del_mid.txt", doc_path, status=DOCUMENT_STATUS_PROCESSING)
            doc_del_id = doc_del.id
            col_del = doc_del.vector_collection_name
            cols.append(col_del)

            def claim_delete_during_summary(**_kwargs):
                sdb = SessionLocal()
                try:
                    sdb.query(Document).filter(Document.id == doc_del_id).update(
                        {
                            Document.status: DOCUMENT_STATUS_DELETING,
                            Document.ingestion_job_token: None,
                            Document.lease_expires_at: None,
                        },
                        synchronize_session=False,
                    )
                    sdb.commit()
                finally:
                    sdb.close()
                return {"document_name": "del_mid.txt", "summary": "SHOULD_NOT_PUBLISH"}

            with patch(
                "app.workers.ingestion_worker.rag_engine.generate_auto_summary",
                side_effect=claim_delete_during_summary,
            ):
                ingest_document_task(
                    doc_id=doc_del_id, file_path=doc_path, user_id=user_a_id,
                    collection_name=col_del, filename="del_mid.txt", ext=".txt", file_size=64,
                )

            db.expire_all()
            d_after = db.query(Document).filter(Document.id == doc_del_id).first()
            assert d_after.status == DOCUMENT_STATUS_DELETING
            assert d_after.summary is None
            assert vector_store_service.count_vectors(col_del) == 0

            # Case B: Newer worker token takes over -> stale worker cannot overwrite or delete vectors
            doc_race = _create_doc(db, user_a_id, "race.txt", doc_path, status=DOCUMENT_STATUS_PROCESSING)
            doc_race_id = doc_race.id
            col_race = doc_race.vector_collection_name
            cols.append(col_race)

            def supersede_with_newer_worker(**_kwargs):
                sdb = SessionLocal()
                try:
                    sdb.query(Document).filter(Document.id == doc_race_id).update(
                        {
                            Document.ingestion_job_token: "newer-worker-token",
                            Document.lease_expires_at: utc_now_naive() + INGESTION_LEASE_DURATION,
                            Document.status: DOCUMENT_STATUS_READY,
                            Document.summary: "NEWER_WORKER_SUMMARY",
                            Document.chunk_count: 5,
                        },
                        synchronize_session=False,
                    )
                    sdb.commit()
                finally:
                    sdb.close()
                return {"document_name": "race.txt", "summary": "STALE_WORKER_SUMMARY"}

            with patch(
                "app.workers.ingestion_worker.rag_engine.generate_auto_summary",
                side_effect=supersede_with_newer_worker,
            ):
                ingest_document_task(
                    doc_id=doc_race_id, file_path=doc_path, user_id=user_a_id,
                    collection_name=col_race, filename="race.txt", ext=".txt", file_size=64,
                    job_token="stale-worker-token",
                )

            db.expire_all()
            r_after = db.query(Document).filter(Document.id == doc_race_id).first()
            assert r_after.status == DOCUMENT_STATUS_READY
            assert r_after.summary == "NEWER_WORKER_SUMMARY"
            assert r_after.chunk_count == 5
            # Crucial: stale worker must NOT delete the collection owned by the newer attempt!
            assert vector_store_service.count_vectors(col_race) > 0
        finally:
            db.close()
            _safe_cleanup([user_a_id], cols)


def test_zero_indexed_chunks_never_marked_ready():
    """If add_document_chunks returns 0, document must be marked 'failed', never 'ready'."""
    with tempfile.TemporaryDirectory() as tmpdir:
        doc_path = os.path.join(tmpdir, "zero_chunks.txt")
        Path(doc_path).write_text("--- [Page 1] ---\nValid text whose vector indexing fails silently.")

        db = SessionLocal()
        user_a, _ = _create_user(db, "zero_idx")
        user_a_id = user_a.id
        cols: list[str] = []
        try:
            doc = _create_doc(db, user_a_id, "zero_chunks.txt", doc_path, status=DOCUMENT_STATUS_PROCESSING)
            doc_id = doc.id
            cols.append(doc.vector_collection_name)

            with patch(
                "app.workers.ingestion_worker.vector_store_service.add_document_chunks",
                return_value=0,
            ) as mock_add_chunks:
                ingest_document_task(
                    doc_id=doc_id, file_path=doc_path, user_id=user_a_id,
                    collection_name=doc.vector_collection_name, filename="zero_chunks.txt",
                    ext=".txt", file_size=64,
                )

            mock_add_chunks.assert_called_once()
            called_chunks = mock_add_chunks.call_args.kwargs.get("chunks")
            if called_chunks is None and len(mock_add_chunks.call_args.args) >= 2:
                called_chunks = mock_add_chunks.call_args.args[1]
            assert called_chunks, "Worker must reach add_document_chunks with non-empty chunks"

            db.expire_all()
            updated = db.query(Document).filter(Document.id == doc_id).first()
            assert updated.status == DOCUMENT_STATUS_FAILED
            assert updated.chunk_count == 0
            assert updated.ingestion_job_token is None
            assert updated.lease_expires_at is None
        finally:
            db.close()
            _safe_cleanup([user_a_id], cols)


def test_lease_columns_migration_preserves_existing_rows():
    """Additive lease-column migration is idempotent and preserves existing documents."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "legacy_docs.db"
        temp_engine = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False},
        )
        try:
            with temp_engine.begin() as conn:
                conn.exec_driver_sql(
                    """
                    CREATE TABLE documents (
                        id INTEGER PRIMARY KEY,
                        user_id INTEGER NOT NULL,
                        filename VARCHAR NOT NULL,
                        file_type VARCHAR NOT NULL,
                        file_size INTEGER NOT NULL,
                        file_path VARCHAR NOT NULL,
                        chunk_count INTEGER,
                        vector_collection_name VARCHAR NOT NULL,
                        status VARCHAR,
                        summary TEXT,
                        error_message VARCHAR,
                        uploaded_at DATETIME
                    )
                    """
                )
                conn.exec_driver_sql(
                    "INSERT INTO documents (user_id, filename, file_type, file_size, file_path, "
                    "chunk_count, vector_collection_name, status) VALUES "
                    "(1, 'keep1.pdf', '.pdf', 100, '/none/1.pdf', 3, 'col_1', 'ready'),"
                    "(2, 'keep2.txt', '.txt', 50, '/none/2.txt', 1, 'col_2', 'failed')"
                )

            ensure_documents_lease_columns(temp_engine)
            ensure_documents_lease_columns(temp_engine)  # Idempotent second call

            with temp_engine.connect() as conn:
                cols = {c["name"] for c in inspect(conn).get_columns("documents")}
                assert "ingestion_job_token" in cols
                assert "lease_expires_at" in cols
                rows = conn.exec_driver_sql(
                    "SELECT filename, status, ingestion_job_token, lease_expires_at "
                    "FROM documents ORDER BY id"
                ).fetchall()
                assert rows == [
                    ("keep1.pdf", "ready", None, None),
                    ("keep2.txt", "failed", None, None),
                ]
        finally:
            temp_engine.dispose()


def test_heartbeat_lost_during_ingestion():
    """Simulate hb.lost = True mid-ingestion across owned, deleting, and superseded states."""
    with tempfile.TemporaryDirectory() as tmpdir:
        doc_path = os.path.join(tmpdir, "hb_lost.txt")
        Path(doc_path).write_text("--- [Page 1] ---\nContent processed when heartbeat fails.")

        db = SessionLocal()
        user_a, _ = _create_user(db, "hb_lost")
        user_a_id = user_a.id
        cols: list[str] = []
        try:
            # Shared fake heartbeat context manager we can flip mid-run
            active_hb: dict = {}

            class FakeHeartbeat:
                def __init__(self, *_args, **_kwargs):
                    self.lost = False
                    active_hb["instance"] = self

                def __enter__(self):
                    return self

                def __exit__(self, *_args):
                    return None

            # --- Sub-case A: Still owns 'processing' row when hb.lost before vector write ---
            doc_a = _create_doc(db, user_a_id, "hb_owned.txt", doc_path, status=DOCUMENT_STATUS_PROCESSING)
            doc_a_id = doc_a.id
            col_a = doc_a.vector_collection_name
            cols.append(col_a)

            orig_create_chunks = __import__(
                "app.workers.ingestion_worker", fromlist=["chunker_service"]
            ).chunker_service.create_chunks

            def chunks_and_lose_hb(*args, **kwargs):
                res = orig_create_chunks(*args, **kwargs)
                active_hb["instance"].lost = True
                return res

            with patch("app.workers.ingestion_worker._LeaseHeartbeat", FakeHeartbeat), patch(
                "app.workers.ingestion_worker.chunker_service.create_chunks",
                side_effect=chunks_and_lose_hb,
            ), patch(
                "app.workers.ingestion_worker.vector_store_service.add_document_chunks"
            ) as mock_add, patch(
                "app.workers.ingestion_worker.rag_engine.generate_auto_summary"
            ) as mock_summary:
                ingest_document_task(
                    doc_id=doc_a_id, file_path=doc_path, user_id=user_a_id,
                    collection_name=col_a, filename="hb_owned.txt", ext=".txt", file_size=64,
                    job_token="hb-tok-owned",
                )

            mock_add.assert_not_called()
            mock_summary.assert_not_called()
            db.expire_all()
            row_a = db.query(Document).filter(Document.id == doc_a_id).first()
            assert row_a.status == DOCUMENT_STATUS_FAILED
            assert row_a.summary is None
            assert row_a.ingestion_job_token is None
            assert row_a.lease_expires_at is None
            assert "active lease" in (row_a.error_message or "").lower()

            # --- Sub-case B: Row entered 'deleting' while hb.lost after vector write ---
            doc_b = _create_doc(db, user_a_id, "hb_del.txt", doc_path, status=DOCUMENT_STATUS_PROCESSING)
            doc_b_id = doc_b.id
            col_b = doc_b.vector_collection_name
            cols.append(col_b)
            orig_add = vector_store_service.add_document_chunks

            def add_then_delete_and_lose_hb(**kwargs):
                cnt = orig_add(**kwargs)
                sdb = SessionLocal()
                try:
                    sdb.query(Document).filter(Document.id == doc_b_id).update(
                        {
                            Document.status: DOCUMENT_STATUS_DELETING,
                            Document.ingestion_job_token: None,
                            Document.lease_expires_at: None,
                        },
                        synchronize_session=False,
                    )
                    sdb.commit()
                finally:
                    sdb.close()
                active_hb["instance"].lost = True
                return cnt

            with patch("app.workers.ingestion_worker._LeaseHeartbeat", FakeHeartbeat), patch(
                "app.workers.ingestion_worker.vector_store_service.add_document_chunks",
                side_effect=add_then_delete_and_lose_hb,
            ), patch(
                "app.workers.ingestion_worker.rag_engine.generate_auto_summary"
            ) as mock_summary_b:
                ingest_document_task(
                    doc_id=doc_b_id, file_path=doc_path, user_id=user_a_id,
                    collection_name=col_b, filename="hb_del.txt", ext=".txt", file_size=64,
                    job_token="hb-tok-del",
                )

            mock_summary_b.assert_not_called()
            db.expire_all()
            row_b = db.query(Document).filter(Document.id == doc_b_id).first()
            assert row_b.status == DOCUMENT_STATUS_DELETING
            assert row_b.summary is None
            assert vector_store_service.count_vectors(col_b) == 0

            # --- Sub-case C: Newer job token owns row when hb.lost after vector write ---
            doc_c = _create_doc(db, user_a_id, "hb_sup.txt", doc_path, status=DOCUMENT_STATUS_PROCESSING)
            doc_c_id = doc_c.id
            col_c = doc_c.vector_collection_name
            cols.append(col_c)
            newer_exp = utc_now_naive() + INGESTION_LEASE_DURATION

            def add_then_supersede_and_lose_hb(**kwargs):
                cnt = orig_add(**kwargs)
                sdb = SessionLocal()
                try:
                    sdb.query(Document).filter(Document.id == doc_c_id).update(
                        {
                            Document.status: DOCUMENT_STATUS_PROCESSING,
                            Document.ingestion_job_token: "newer-hb-token",
                            Document.lease_expires_at: newer_exp,
                            Document.error_message: None,
                        },
                        synchronize_session=False,
                    )
                    sdb.commit()
                finally:
                    sdb.close()
                active_hb["instance"].lost = True
                return cnt

            with patch("app.workers.ingestion_worker._LeaseHeartbeat", FakeHeartbeat), patch(
                "app.workers.ingestion_worker.vector_store_service.add_document_chunks",
                side_effect=add_then_supersede_and_lose_hb,
            ), patch(
                "app.workers.ingestion_worker.rag_engine.generate_auto_summary"
            ) as mock_summary_c:
                ingest_document_task(
                    doc_id=doc_c_id, file_path=doc_path, user_id=user_a_id,
                    collection_name=col_c, filename="hb_sup.txt", ext=".txt", file_size=64,
                    job_token="stale-hb-token",
                )

            mock_summary_c.assert_not_called()
            db.expire_all()
            row_c = db.query(Document).filter(Document.id == doc_c_id).first()
            assert row_c.status == DOCUMENT_STATUS_PROCESSING
            assert row_c.ingestion_job_token == "newer-hb-token"
            assert row_c.error_message is None
            assert row_c.summary is None
            assert vector_store_service.count_vectors(col_c) > 0
        finally:
            db.close()
            _safe_cleanup([user_a_id], cols)


def test_partial_vector_write_exception_cleans_obsolete_collection():
    """Partial vector write raising an exception cleans up obsolete collection safely."""
    with tempfile.TemporaryDirectory() as tmpdir:
        doc_path = os.path.join(tmpdir, "partial_vec.txt")
        Path(doc_path).write_text("--- [Page 1] ---\nText partially written before exception.")

        db = SessionLocal()
        user_a, _ = _create_user(db, "partial_vec")
        user_a_id = user_a.id
        cols: list[str] = []
        try:
            orig_add = vector_store_service.add_document_chunks

            # Sub-case A: Document entered 'deleting' during partial write that raises
            doc_del = _create_doc(db, user_a_id, "partial_del.txt", doc_path, status=DOCUMENT_STATUS_PROCESSING)
            doc_del_id = doc_del.id
            col_del = doc_del.vector_collection_name
            cols.append(col_del)

            del_observed: dict[str, int] = {}

            def partial_write_then_delete_and_raise(**kwargs):
                del_observed["written"] = orig_add(**kwargs)
                del_observed["pre_failure_vectors"] = vector_store_service.count_vectors(col_del)
                sdb = SessionLocal()
                try:
                    sdb.query(Document).filter(Document.id == doc_del_id).update(
                        {
                            Document.status: DOCUMENT_STATUS_DELETING,
                            Document.ingestion_job_token: None,
                            Document.lease_expires_at: None,
                        },
                        synchronize_session=False,
                    )
                    sdb.commit()
                finally:
                    sdb.close()
                raise RuntimeError("Simulated mid-batch Chroma failure")

            with patch(
                "app.workers.ingestion_worker.vector_store_service.add_document_chunks",
                side_effect=partial_write_then_delete_and_raise,
            ):
                ingest_document_task(
                    doc_id=doc_del_id, file_path=doc_path, user_id=user_a_id,
                    collection_name=col_del, filename="partial_del.txt", ext=".txt", file_size=64,
                    job_token="tok-partial-del",
                )

            assert del_observed.get("written", 0) > 0, f"Sub-case A must write vectors before failing: {del_observed}"
            assert del_observed.get("pre_failure_vectors", 0) > 0
            db.expire_all()
            assert db.query(Document).filter(Document.id == doc_del_id).first().status == DOCUMENT_STATUS_DELETING
            assert vector_store_service.count_vectors(col_del) == 0

            # Sub-case B: Newer job token owns collection during partial write exception -> preserved
            doc_sup = _create_doc(db, user_a_id, "partial_sup.txt", doc_path, status=DOCUMENT_STATUS_PROCESSING)
            doc_sup_id = doc_sup.id
            col_sup = doc_sup.vector_collection_name
            cols.append(col_sup)
            sup_observed: dict[str, int] = {}

            def partial_write_then_supersede_and_raise(**kwargs):
                sup_observed["written"] = orig_add(**kwargs)
                sup_observed["pre_failure_vectors"] = vector_store_service.count_vectors(col_sup)
                sdb = SessionLocal()
                try:
                    sdb.query(Document).filter(Document.id == doc_sup_id).update(
                        {
                            Document.status: DOCUMENT_STATUS_PROCESSING,
                            Document.ingestion_job_token: "newer-partial-tok",
                            Document.lease_expires_at: utc_now_naive() + INGESTION_LEASE_DURATION,
                        },
                        synchronize_session=False,
                    )
                    sdb.commit()
                finally:
                    sdb.close()
                raise RuntimeError("Simulated stale mid-batch failure")

            with patch(
                "app.workers.ingestion_worker.vector_store_service.add_document_chunks",
                side_effect=partial_write_then_supersede_and_raise,
            ):
                ingest_document_task(
                    doc_id=doc_sup_id, file_path=doc_path, user_id=user_a_id,
                    collection_name=col_sup, filename="partial_sup.txt", ext=".txt", file_size=64,
                    job_token="stale-partial-tok",
                )

            assert sup_observed.get("written", 0) > 0, f"Sub-case B must write vectors before failing: {sup_observed}"
            assert sup_observed.get("pre_failure_vectors", 0) > 0

            db.expire_all()
            row_sup = db.query(Document).filter(Document.id == doc_sup_id).first()
            assert row_sup.ingestion_job_token == "newer-partial-tok"
            assert row_sup.status == DOCUMENT_STATUS_PROCESSING
            assert vector_store_service.count_vectors(col_sup) > 0
        finally:
            db.close()
            _safe_cleanup([user_a_id], cols)


def test_auto_summary_requires_ready_status_and_ownership():
    """GET /documents/auto-summary/{id} enforces status='ready' and ownership."""
    with tempfile.TemporaryDirectory() as tmpdir:
        absent = os.path.join(tmpdir, "doc.txt")
        db = SessionLocal()
        user_a, token_a = _create_user(db, "sum_owner")
        user_b, token_b = _create_user(db, "sum_other")
        user_a_id, user_b_id = user_a.id, user_b.id
        cols: list[str] = []
        try:
            doc_proc = _create_doc(db, user_a_id, "proc.txt", absent, status=DOCUMENT_STATUS_PROCESSING)
            doc_del = _create_doc(db, user_a_id, "del.txt", absent, status=DOCUMENT_STATUS_DELETING)
            doc_fail = _create_doc(db, user_a_id, "fail.txt", absent, status=DOCUMENT_STATUS_FAILED)
            doc_ready_cached = _create_doc(
                db, user_a_id, "ready_c.txt", absent, status=DOCUMENT_STATUS_READY, summary="Cached summary."
            )
            doc_ready_gen = _create_doc(
                db, user_a_id, "ready_g.txt", absent, status=DOCUMENT_STATUS_READY, summary=None
            )
            cols.extend([
                doc_proc.vector_collection_name,
                doc_del.vector_collection_name,
                doc_fail.vector_collection_name,
                doc_ready_cached.vector_collection_name,
                doc_ready_gen.vector_collection_name,
            ])
            headers_a = {"Authorization": f"Bearer {token_a}"}
            headers_b = {"Authorization": f"Bearer {token_b}"}

            with patch("app.api.v1.endpoints.documents.rag_engine.generate_auto_summary") as mock_gen:
                # 1. Processing -> 409
                r_proc = client.get(f"/api/v1/documents/auto-summary/{doc_proc.id}", headers=headers_a)
                assert r_proc.status_code == 409, r_proc.text
                # 2. Deleting -> 409
                r_del = client.get(f"/api/v1/documents/auto-summary/{doc_del.id}", headers=headers_a)
                assert r_del.status_code == 409, r_del.text
                # 3. Failed -> 409
                r_fail = client.get(f"/api/v1/documents/auto-summary/{doc_fail.id}", headers=headers_a)
                assert r_fail.status_code == 409, r_fail.text
                # 5. Non-owner -> 404
                r_other = client.get(f"/api/v1/documents/auto-summary/{doc_ready_cached.id}", headers=headers_b)
                assert r_other.status_code == 404, r_other.text
                mock_gen.assert_not_called()

                # 4a. Ready with cached summary -> 200 without calling generator
                r_cached = client.get(f"/api/v1/documents/auto-summary/{doc_ready_cached.id}", headers=headers_a)
                assert r_cached.status_code == 200, r_cached.text
                assert r_cached.json()["summary"] == "Cached summary."
                mock_gen.assert_not_called()

            # 4b. Ready without cached summary -> calls generator and returns 200
            with patch(
                "app.api.v1.endpoints.documents.rag_engine.generate_auto_summary",
                return_value={"document_name": "ready_g.txt", "summary": "Generated summary."},
            ) as mock_gen_ready:
                r_gen = client.get(f"/api/v1/documents/auto-summary/{doc_ready_gen.id}", headers=headers_a)
                assert r_gen.status_code == 200, r_gen.text
                assert r_gen.json()["summary"] == "Generated summary."
                mock_gen_ready.assert_called_once()
        finally:
            db.close()
            _safe_cleanup([user_a_id, user_b_id], cols)


def test_wave1_uses_isolated_database_and_startup_migrations():
    """Verify Wave 1 suite, startup reconciliation, and migrations run only on the temp DB."""
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    prod_db = (PROJECT_ROOT / "data" / "docmind.db").resolve()
    configured_db = Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve()
    assert configured_db == isolated_db.resolve()
    assert configured_db != prod_db

    with engine.connect() as conn:
        cols = {c["name"] for c in inspect(conn).get_columns("documents")}
        assert "ingestion_job_token" in cols
        assert "lease_expires_at" in cols


if __name__ == "__main__":
    tests = [
        test_wave1_uses_isolated_database_and_startup_migrations,
        test_stale_worker_success_after_delete_and_id_reuse,
        test_stale_worker_failure_after_delete_and_id_reuse,
        test_cross_user_filename_hidden_in_chat_history,
        test_stream_and_sync_chat_after_doc_deleted_and_id_reused,
        test_active_lease_blocks_delete_and_expired_lease_recovers,
        test_heartbeat_renews_active_lease_and_stops_on_mismatch,
        test_two_phase_delete_tombstone_and_retryable_failures,
        test_worker_cannot_restore_deleting_or_overwrite_newer_job_token,
        test_zero_indexed_chunks_never_marked_ready,
        test_lease_columns_migration_preserves_existing_rows,
        test_heartbeat_lost_during_ingestion,
        test_partial_vector_write_exception_cleans_obsolete_collection,
        test_auto_summary_requires_ready_status_and_ownership,
    ]
    for fn in tests:
        print(f"--- Running {fn.__name__} ---")
        fn()
        print(f"✓ {fn.__name__} PASSED")
    print(f"\nALL {len(tests)} WAVE 1 CLOSURE SECURITY TESTS PASSED!")
