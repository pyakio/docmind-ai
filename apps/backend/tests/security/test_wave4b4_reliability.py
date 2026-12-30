"""Isolated regression tests for Wave 4B-4 reliability & race-condition hardening.

Covers:
1. ChromaDB pending-delete registry durability (parent-dir fsync after os.replace)
   and cross-instance/cross-process lock preventing lost pending-delete updates.
2. Ingestion worker heartbeat retry: retries transient DB errors up to bound,
   resets counter on renewal, and stops immediately on definitive ownership loss.
3. SMTP IPv6 bracketed literal unwrapping before passing host to smtplib.
4. Chat query document-deletion race: response reflects persisted document_id/name
   when document transitions to 'deleting' during generation.
5. ChatService.list_threads SQL-aggregated message counts (owner-isolated, no content load).
"""

import json
import os
import sys
import tempfile
import threading
import time
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.core.config import PROJECT_ROOT, settings
from app.core.security import create_access_token, get_password_hash
from app.db.models import ChatMessage, ConversationThread, Document, User
from app.db.session import SessionLocal
from app.main import app
from app.rag.vectorstore.chroma import ChromaVectorStore
from app.services.chat_service import chat_service
from app.services.email_service import _send_via_smtp
from app.workers.ingestion_worker import _LeaseHeartbeat

client = TestClient(app)


def test_wave4b4_uses_isolated_database():
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    prod_db = (PROJECT_ROOT / "data" / "docmind.db").resolve()
    configured_db = Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve()
    assert configured_db == isolated_db.resolve()
    assert configured_db != prod_db


def test_chroma_pending_delete_fsync_and_cross_instance_lock():
    with tempfile.TemporaryDirectory() as tmpdir:
        with patch.object(settings, "CHROMADB_DIR", tmpdir):
            s1 = ChromaVectorStore()
            s2 = ChromaVectorStore()
            try:
                # 1. Parent directory fsync is invoked after os.replace on POSIX only
                fsync_fds = []
                orig_fsync = os.fsync
                orig_open = os.open

                def _track_fsync(fd):
                    fsync_fds.append(fd)
                    return orig_fsync(fd)

                def _fail_dir_open(path, flags, *args, **kwargs):
                    if os.path.abspath(str(path)) == os.path.abspath(tmpdir):
                        raise OSError("simulated dir fsync failure")
                    return orig_open(path, flags, *args, **kwargs)

                supports_dir_fsync = os.name != "nt" and hasattr(os, "O_RDONLY")
                if supports_dir_fsync:
                    with patch("app.rag.vectorstore.chroma.os.fsync", side_effect=_track_fsync):
                        s1._save_pending_deletes({"col_a": [str(uuid.uuid4())]})
                    # Expect >= 2 fsync calls: temp file + parent directory
                    assert len(fsync_fds) >= 2, f"Expected file + dir fsync, got {len(fsync_fds)}"

                    # 2. Failed parent-dir fsync propagates error before continuing
                    with patch("app.rag.vectorstore.chroma.os.open", side_effect=_fail_dir_open):
                        try:
                            s1._save_pending_deletes({"col_fail": [str(uuid.uuid4())]})
                            raise AssertionError("Expected OSError from dir fsync failure")
                        except OSError as err:
                            assert "simulated dir fsync failure" in str(err)
                else:
                    # Native Windows: only temp-file fsync runs and directory open is never attempted
                    dir_opened = False

                    def _track_win_open(path, flags, *args, **kwargs):
                        nonlocal dir_opened
                        if os.path.abspath(str(path)) == os.path.abspath(tmpdir):
                            dir_opened = True
                        return orig_open(path, flags, *args, **kwargs)

                    with (
                        patch("app.rag.vectorstore.chroma.os.fsync", side_effect=_track_fsync),
                        patch("app.rag.vectorstore.chroma.os.open", side_effect=_track_win_open),
                    ):
                        s1._save_pending_deletes({"col_a": [str(uuid.uuid4())]})
                    assert len(fsync_fds) == 1, f"Expected file-only fsync on Windows, got {len(fsync_fds)}"
                    assert not dir_opened, "Directory os.open must not be called on native Windows"

                # 3. Two distinct ChromaVectorStore instances serialize registry updates via file lock
                entered = threading.Event()
                release = threading.Event()
                s2_finished = threading.Event()
                errors: list[Exception] = []

                def _hold_lock():
                    try:
                        with s1._registry_lock():
                            entered.set()
                            assert release.wait(timeout=5.0)
                            data = s1._load_pending_deletes() or {}
                            data["col_one"] = [str(uuid.uuid4())]
                            s1._save_pending_deletes(data)
                    except Exception as exc:
                        errors.append(exc)

                def _wait_and_write():
                    try:
                        assert entered.wait(timeout=5.0)
                        with s2._registry_lock():
                            data = s2._load_pending_deletes() or {}
                            data["col_two"] = [str(uuid.uuid4())]
                            s2._save_pending_deletes(data)
                    except Exception as exc:
                        errors.append(exc)
                    finally:
                        s2_finished.set()

                t1 = threading.Thread(target=_hold_lock)
                t2 = threading.Thread(target=_wait_and_write)
                t1.start()
                t2.start()
                assert entered.wait(timeout=5.0)
                # s2 must stay blocked on flock while s1 holds it
                time.sleep(0.1)
                assert not s2_finished.is_set()
                release.set()
                t1.join(timeout=5.0)
                t2.join(timeout=5.0)
                assert not errors, errors
                final_data = json.loads(s1._pending_deletes_path().read_text(encoding="utf-8"))
                assert "col_one" in final_data and "col_two" in final_data

                # 4. Simulated native Windows branch skips directory os.open without mutating global os.name
                from types import SimpleNamespace
                from app.rag.vectorstore import chroma as chroma_mod

                def _win_forbid_dir_open(path, flags, *args, **kwargs):
                    if os.path.abspath(str(path)) == os.path.abspath(tmpdir):
                        raise PermissionError("Windows rejects os.open on directories")
                    return orig_open(path, flags, *args, **kwargs)

                fake_win_os = SimpleNamespace(
                    name="nt",
                    O_RDONLY=getattr(os, "O_RDONLY", 0),
                    open=_win_forbid_dir_open,
                    fsync=orig_fsync,
                    close=os.close,
                )
                tmpdir_path = Path(tmpdir)
                with patch.object(chroma_mod, "os", fake_win_os):
                    chroma_mod._fsync_parent_dir(tmpdir_path)
            finally:
                for store in (s1, s2):
                    if store.client is not None:
                        close_fn = getattr(store.client, "close", None)
                        if callable(close_fn):
                            close_fn()


def test_chroma_interrupted_sqlite_metadata_cleanup_on_retry():
    import sqlite3

    with tempfile.TemporaryDirectory() as tmpdir:
        with patch.object(settings, "CHROMADB_DIR", tmpdir):
            store = ChromaVectorStore()
            try:
                # Create an active collection and a target collection with real documents
                active_col = store.get_or_create_collection("active_keep")
                active_col.add(
                    ids=["a1"],
                    embeddings=[[0.1, 0.2, 0.3]],
                    documents=["ACTIVE_KEEP_SECRET"],
                    metadatas=[{"owner": "keep"}],
                )
                victim_col = store.get_or_create_collection("victim_partial")
                victim_col.add(
                    ids=["v1"],
                    embeddings=[[0.4, 0.5, 0.6]],
                    documents=["VICTIM_ORPHAN_SECRET"],
                    metadatas=[{"owner": "victim"}],
                )

                exists, _, active_ids = store._read_catalog_state("victim_partial")
                victim_seg_ids = store._read_all_collection_segment_ids("victim_partial")
                assert exists is True
                assert len(victim_seg_ids) >= 2  # captures both VECTOR and METADATA segments

                # Simulate interrupted ChromaDB 0.4.24 delete: collection row removed,
                # while segment rows, embeddings, metadata, and FTS text remain orphaned.
                sqlite_path = Path(tmpdir) / "chroma.sqlite3"
                store._save_pending_deletes({"victim_partial": victim_seg_ids})
                with closing(sqlite3.connect(str(sqlite_path))) as conn:
                    conn.execute("DELETE FROM collections WHERE name = 'victim_partial'")
                    conn.commit()

                # Confirm orphaned secret text is still present in SQLite before retry
                with closing(sqlite3.connect(str(sqlite_path))) as conn:
                    before_fts = conn.execute(
                        "SELECT COUNT(*) FROM embedding_fulltext_search WHERE string_value LIKE '%VICTIM_ORPHAN_SECRET%'"
                    ).fetchone()[0]
                    assert before_fts > 0

                # If SQLite cleanup fails, delete_collection returns False and keeps pending entry
                with patch.object(store, "_cleanup_orphaned_sqlite_metadata", return_value=victim_seg_ids):
                    assert store.delete_collection("victim_partial") is False
                assert "victim_partial" in store.list_pending_deletes()

                # Successful retry clears orphaned SQLite metadata/FTS/embeddings AND registry
                assert store.delete_collection("victim_partial") is True
                assert "victim_partial" not in store.list_pending_deletes()

                with closing(sqlite3.connect(str(sqlite_path))) as conn:
                    after_fts = conn.execute(
                        "SELECT COUNT(*) FROM embedding_fulltext_search WHERE string_value LIKE '%VICTIM_ORPHAN_SECRET%'"
                    ).fetchone()[0]
                    after_meta = conn.execute(
                        "SELECT COUNT(*) FROM embedding_metadata WHERE string_value LIKE '%VICTIM_ORPHAN_SECRET%'"
                    ).fetchone()[0]
                    placeholders = ",".join("?" for _ in victim_seg_ids)
                    after_emb = conn.execute(
                        f"SELECT COUNT(*) FROM embeddings WHERE segment_id IN ({placeholders})",
                        tuple(victim_seg_ids),
                    ).fetchone()[0]
                    after_seg = conn.execute(
                        f"SELECT COUNT(*) FROM segments WHERE id IN ({placeholders})",
                        tuple(victim_seg_ids),
                    ).fetchone()[0]
                    active_fts = conn.execute(
                        "SELECT COUNT(*) FROM embedding_fulltext_search WHERE string_value LIKE '%ACTIVE_KEEP_SECRET%'"
                    ).fetchone()[0]
                    assert after_fts == 0
                    assert after_meta == 0
                    assert after_emb == 0
                    assert after_seg == 0
                    assert active_fts > 0
                    assert active_ids  # silence unused warning
            finally:
                close_fn = getattr(store.client, "close", None)
                if callable(close_fn):
                    close_fn()


def test_heartbeat_retries_transient_errors_and_stops_on_lost():
    # 1. Survives 2 transient DB errors followed by renewed
    statuses = iter(["error", "error", "renewed", "renewed"])
    calls = {"count": 0}

    def _fake_renew(*_args, **_kwargs):
        calls["count"] += 1
        return next(statuses, "renewed")

    with patch("app.workers.ingestion_worker._renew_ingestion_lease_status", side_effect=_fake_renew):
        with _LeaseHeartbeat(
            doc_id=1,
            user_id=1,
            collection_name="c",
            job_token="tok",
            interval_seconds=0.01,
            max_transient_errors=3,
            retry_delay_seconds=0.01,
        ) as hb:
            deadline = time.time() + 2.0
            while calls["count"] < 4 and time.time() < deadline:
                time.sleep(0.01)
            assert not hb.lost
            assert calls["count"] >= 3

    # 2. Gives up after max_transient_errors consecutive transient failures
    with patch("app.workers.ingestion_worker._renew_ingestion_lease_status", return_value="error"):
        with _LeaseHeartbeat(
            doc_id=1,
            user_id=1,
            collection_name="c",
            job_token="tok",
            interval_seconds=0.01,
            max_transient_errors=3,
            retry_delay_seconds=0.01,
        ) as hb:
            deadline = time.time() + 2.0
            while not hb.lost and time.time() < deadline:
                time.sleep(0.01)
            assert hb.lost

    # 3. Stops immediately on definitive 'lost' (no retries)
    lost_calls = {"count": 0}

    def _fake_lost(*_args, **_kwargs):
        lost_calls["count"] += 1
        return "lost"

    with patch("app.workers.ingestion_worker._renew_ingestion_lease_status", side_effect=_fake_lost):
        with _LeaseHeartbeat(
            doc_id=1,
            user_id=1,
            collection_name="c",
            job_token="tok",
            interval_seconds=0.01,
            max_transient_errors=3,
            retry_delay_seconds=0.01,
        ) as hb:
            deadline = time.time() + 2.0
            while not hb.lost and time.time() < deadline:
                time.sleep(0.01)
            assert hb.lost
            time.sleep(0.05)
            assert lost_calls["count"] == 1


def test_smtp_ipv6_bracketed_host_unwrapped():
    orig_host = settings.SMTP_HOST
    orig_port = settings.SMTP_PORT
    orig_from = settings.EMAIL_FROM_ADDRESS
    orig_tls = settings.SMTP_USE_TLS
    orig_ssl = settings.SMTP_USE_SSL
    orig_user = settings.SMTP_USERNAME
    try:
        settings.SMTP_HOST = "[::1]"
        settings.SMTP_PORT = 1025
        settings.EMAIL_FROM_ADDRESS = "noreply@docmind.local"
        settings.SMTP_USE_TLS = False
        settings.SMTP_USE_SSL = False
        settings.SMTP_USERNAME = ""

        mock_server = MagicMock()
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_server
        with patch("app.services.email_service.smtplib.SMTP", return_value=mock_cm) as mock_smtp:
            _send_via_smtp("user@example.com", "Test", "Body")
            assert mock_smtp.call_args.args[0] == "::1"
            assert mock_smtp.call_args.args[1] == 1025
            mock_server.send_message.assert_called_once()
    finally:
        settings.SMTP_HOST = orig_host
        settings.SMTP_PORT = orig_port
        settings.EMAIL_FROM_ADDRESS = orig_from
        settings.SMTP_USE_TLS = orig_tls
        settings.SMTP_USE_SSL = orig_ssl
        settings.SMTP_USERNAME = orig_user


def test_chat_query_document_deletion_race_and_thread_counts():
    db = SessionLocal()
    try:
        tag = uuid.uuid4().hex[:8]
        user = User(
            full_name="Race User",
            email=f"race.{tag}@example.com",
            hashed_password=get_password_hash("StrongPassword!2026"),
            is_active=True,
            password_reset_required=False,
        )
        other = User(
            full_name="Other User",
            email=f"other.{tag}@example.com",
            hashed_password=get_password_hash("StrongPassword!2026"),
            is_active=True,
            password_reset_required=False,
        )
        db.add_all([user, other])
        db.commit()
        db.refresh(user)
        db.refresh(other)

        doc = Document(
            user_id=user.id,
            filename="secret_report.pdf",
            file_type="pdf",
            file_size=123,
            file_path=f"/tmp/fake_{tag}.pdf",
            chunk_count=2,
            vector_collection_name=f"col_race_{tag}",
            status="ready",
        )
        thread = ConversationThread(
            id=f"thread_race_{tag}",
            user_id=user.id,
            title="Race Thread",
        )
        empty_thread = ConversationThread(
            id=f"thread_empty_{tag}",
            user_id=user.id,
            title="Empty Thread",
        )
        db.add_all([doc, thread, empty_thread])
        db.commit()
        db.refresh(doc)

        # Simulate concurrent deletion marking doc as 'deleting' during generation
        def _mark_deleting_and_answer(**_kwargs):
            with SessionLocal() as wdb:
                wdb.query(Document).filter(Document.id == doc.id).update(
                    {Document.status: "deleting"}, synchronize_session=False
                )
                wdb.commit()
            return {"answer": "Generated answer", "found_in_document": True}

        token = create_access_token(subject=user.id, token_version=user.token_version or 0)
        with patch(
            "app.api.v1.endpoints.chat.rag_engine.query_document",
            side_effect=_mark_deleting_and_answer,
        ):
            r = client.post(
                "/api/v1/chat/query",
                json={"question": "Summarize this", "document_id": doc.id, "thread_id": thread.id},
                headers={"Authorization": f"Bearer {token}"},
            )
        assert r.status_code == 200, r.text
        body = r.json()
        # Response must match persisted ChatMessage (document dropped during deletion race)
        assert body["document_id"] is None
        assert body["document_name"] is None
        saved_msg = db.query(ChatMessage).filter(ChatMessage.id == body["id"]).first()
        assert saved_msg is not None
        assert saved_msg.document_id is None

        # Foreign message injected into thread must not inflate owner's message_count
        db.add(
            ChatMessage(
                thread_id=thread.id,
                user_id=other.id,
                question="foreign",
                answer="foreign",
                model_used="test",
            )
        )
        db.commit()

        listed = chat_service.list_threads(db, user.id)
        by_id = {t["id"]: t for t in listed}
        assert by_id[thread.id]["message_count"] == 1
        assert by_id[empty_thread.id]["message_count"] == 0

        # Streaming chat closes the request DB session before returning StreamingResponse
        from app.api.v1.endpoints.chat import stream_rag_chat
        from app.schemas.chat import ChatQueryRequest

        closed_flag = {"closed": False}
        orig_close = db.close

        def _track_close():
            closed_flag["closed"] = True
            return orig_close()

        with (
            patch.object(db, "close", side_effect=_track_close),
            patch(
                "app.api.v1.endpoints.chat.rag_engine.query_document_stream",
                return_value=iter([]),
            ),
        ):
            resp = stream_rag_chat(
                ChatQueryRequest(question="Hi stream", thread_id=empty_thread.id),
                db=db,
                current_user=user,
            )
        assert closed_flag["closed"] is True
        assert resp is not None
    finally:
        db.close()


if __name__ == "__main__":
    tests = [
        test_wave4b4_uses_isolated_database,
        test_chroma_pending_delete_fsync_and_cross_instance_lock,
        test_chroma_interrupted_sqlite_metadata_cleanup_on_retry,
        test_heartbeat_retries_transient_errors_and_stops_on_lost,
        test_smtp_ipv6_bracketed_host_unwrapped,
        test_chat_query_document_deletion_race_and_thread_counts,
    ]
    for fn in tests:
        print(f"--- Running {fn.__name__} ---")
        fn()
        print(f"✓ {fn.__name__} PASSED")
    print(f"\nALL {len(tests)} WAVE 4B-4 RELIABILITY TESTS PASSED!")
