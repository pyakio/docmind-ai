"""Isolated regression tests for Wave 4B-8:
1. Document auto-summary DB connection lifecycle & concurrent deletion safety.
2. Cross-process ChromaDB registry locking (real POSIX multi-process test +
   Windows msvcrt backend contract + fail-closed when no OS backend exists).

NOTE: Native Windows msvcrt execution cannot be performed on macOS/Linux hosts;
the Windows branch tests validate protocol semantics (1-byte initialization,
LK_NBLCK retry, LK_UNLCK release on exception, timeout, and fail-closed guard).
"""

import json
import multiprocessing
import os
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.api.v1.endpoints.documents import get_auto_summary
from app.core.config import PROJECT_ROOT, settings
from app.core.security import get_password_hash
from app.db.models import Document, User
from app.db.session import SessionLocal, init_db
from app.rag.vectorstore import chroma as chroma_mod
from app.rag.vectorstore.chroma import ChromaVectorStore

init_db()


def _seed_user_and_doc(db, *, status: str = "ready", summary: str | None = None):
    tag = uuid.uuid4().hex[:8]
    user = User(
        full_name="Summary User",
        email=f"sum.{tag}@example.com",
        hashed_password=get_password_hash("StrongPassword!2026"),
        is_active=True,
        password_reset_required=False,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    doc = Document(
        user_id=user.id,
        filename="annual_report.pdf",
        file_type="pdf",
        file_size=2048,
        file_path=f"/tmp/annual_{tag}.pdf",
        chunk_count=4,
        vector_collection_name=f"col_sum_{tag}",
        status=status,
        summary=summary,
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)
    return user, doc


def _mp_registry_worker(persist_dir: str, key: str, ready_q, release_evt, err_q, attempt_evt=None):
    """Real OS subprocess updating .pending_vector_deletes.json under _registry_lock."""
    store = None
    try:
        if str(BACKEND_DIR) not in sys.path:
            sys.path.insert(0, str(BACKEND_DIR))
        os.environ["CHROMADB_DIR"] = persist_dir
        with patch.object(settings, "CHROMADB_DIR", persist_dir):
            store = ChromaVectorStore()
            real_acquire = chroma_mod._acquire_interprocess_lock

            def _signaling_acquire(lock_file, *args, **kwargs):
                if attempt_evt is not None:
                    attempt_evt.set()
                return real_acquire(lock_file, *args, **kwargs)

            with patch.object(chroma_mod, "_acquire_interprocess_lock", side_effect=_signaling_acquire):
                with store._registry_lock():
                    ready_q.put(key)
                    if release_evt is not None:
                        release_evt.wait(timeout=60.0)
                    data = store._load_pending_deletes() or {}
                    data[key] = [str(uuid.uuid4())]
                    store._save_pending_deletes(data)
    except Exception as exc:
        err_q.put(repr(exc))
    finally:
        if store is not None and store.client is not None:
            close_fn = getattr(store.client, "close", None)
            if callable(close_fn):
                close_fn()


def test_wave4b8_uses_isolated_database():
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    prod_db = (PROJECT_ROOT / "data" / "docmind.db").resolve()
    configured_db = Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve()
    assert configured_db == isolated_db.resolve()
    assert configured_db != prod_db


def test_auto_summary_closes_db_before_model_call_and_persists():
    db = SessionLocal()
    try:
        user, doc = _seed_user_and_doc(db, status="ready", summary=None)
        doc_id, user_id, col_name = doc.id, user.id, doc.vector_collection_name
        events: list[str] = []
        orig_close = db.close

        def _track_close():
            events.append("req_db_closed")
            return orig_close()

        def _fake_summary(**kwargs):
            assert "req_db_closed" in events, "Request DB session must close before model generation"
            assert kwargs["collection_name"] == col_name
            events.append("llm_called")
            return {
                "document_name": kwargs["filename"],
                "summary": "Executive summary generated cleanly.",
                "total_pages": 3,
                "file_size": "0.1 MB",
            }

        with (
            patch.object(db, "close", side_effect=_track_close),
            patch("app.api.v1.endpoints.documents.rag_engine.generate_auto_summary", side_effect=_fake_summary),
        ):
            res = get_auto_summary(doc_id, db=db, current_user=user)

        assert events == ["req_db_closed", "llm_called"]
        assert res["summary"] == "Executive summary generated cleanly."

        with SessionLocal() as verify_db:
            saved = verify_db.query(Document).filter(Document.id == doc_id, Document.user_id == user_id).first()
            assert saved is not None
            assert saved.summary == "Executive summary generated cleanly."
    finally:
        db.close()


def test_auto_summary_model_failure_and_concurrent_deletion_and_isolation():
    db = SessionLocal()
    try:
        user, doc = _seed_user_and_doc(db, status="ready", summary=None)
        other_user, other_doc = _seed_user_and_doc(db, status="ready", summary=None)
        doc_id, other_doc_id = doc.id, other_doc.id

        # 1. Cross-user isolation returns 404
        try:
            get_auto_summary(other_doc_id, db=db, current_user=user)
            raise AssertionError("Expected 404 for another user's document")
        except HTTPException as err:
            assert err.status_code == 404

        # 2. Model exception still happens after db.close() and releases cleanly
        events: list[str] = []
        orig_close = db.close

        def _track_close():
            events.append("closed")
            return orig_close()

        with (
            patch.object(db, "close", side_effect=_track_close),
            patch(
                "app.api.v1.endpoints.documents.rag_engine.generate_auto_summary",
                side_effect=RuntimeError("boom"),
            ),
        ):
            try:
                get_auto_summary(doc_id, db=db, current_user=user)
                raise AssertionError("Expected RuntimeError")
            except RuntimeError as err:
                assert "boom" in str(err)
        assert events == ["closed"]

        # 3. Generic fallback string is NOT persisted into doc.summary
        with patch(
            "app.api.v1.endpoints.documents.rag_engine.generate_auto_summary",
            return_value={
                "document_name": "annual_report.pdf",
                "summary": "annual_report.pdf has been indexed and is ready for questions.",
                "total_pages": 1,
                "file_size": "0.5 MB",
            },
        ):
            res_fb = get_auto_summary(doc_id, db=db, current_user=user)
            assert "ready for questions" in res_fb["summary"]
        with SessionLocal() as vdb:
            assert vdb.query(Document).filter(Document.id == doc_id).first().summary is None

        # 4. Concurrent deletion during generation returns 404 safely
        def _delete_during_gen(**_kwargs):
            with SessionLocal() as wdb:
                wdb.query(Document).filter(Document.id == doc_id).delete()
                wdb.commit()
            return {"document_name": "annual_report.pdf", "summary": "Too late"}

        with patch(
            "app.api.v1.endpoints.documents.rag_engine.generate_auto_summary",
            side_effect=_delete_during_gen,
        ):
            try:
                get_auto_summary(doc_id, db=db, current_user=user)
                raise AssertionError("Expected 404 after concurrent delete")
            except HTTPException as err:
                assert err.status_code == 404
    finally:
        db.close()


def _skip_test(reason: str):
    try:
        import pytest
    except ImportError:
        return f"SKIPPED ({reason})"
    pytest.skip(reason)


def _cleanup_subprocess(proc, timeout: float = 15.0) -> tuple[bool, int | None]:
    """Join a subprocess, terminating (and force-killing as fallback) if it times out.

    Returns (timed_out, exitcode) before closing process resources.
    """
    if proc is None or proc.pid is None:
        return False, None

    proc.join(timeout=timeout)
    timed_out = proc.is_alive()
    if timed_out:
        proc.terminate()
        proc.join(timeout=5.0)
        if proc.is_alive() and hasattr(proc, "kill"):
            proc.kill()
            proc.join(timeout=5.0)
    exit_code = proc.exitcode
    if not proc.is_alive() and hasattr(proc, "close"):
        proc.close()
    return timed_out, exit_code


def test_posix_multiprocess_registry_lock_prevents_lost_updates():
    if chroma_mod.fcntl is None:
        return _skip_test("requires POSIX fcntl")

    with tempfile.TemporaryDirectory() as tmpdir:
        ctx = multiprocessing.get_context("spawn")
        ready_q = ctx.Queue()
        err_q = ctx.Queue()
        release_evt = ctx.Event()
        p2_attempt_evt = ctx.Event()

        p1 = ctx.Process(target=_mp_registry_worker, args=(tmpdir, "proc_one", ready_q, release_evt, err_q, None))
        p2 = ctx.Process(target=_mp_registry_worker, args=(tmpdir, "proc_two", ready_q, None, err_q, p2_attempt_evt))
        p1_timed_out = False
        p2_timed_out = False
        p1_exit = None
        p2_exit = None
        worker_err = None
        try:
            p1.start()
            assert ready_q.get(timeout=15.0) == "proc_one"
            p2.start()
            # Deterministically wait until p2 is right at _acquire_interprocess_lock()
            assert p2_attempt_evt.wait(timeout=15.0), "Second worker never reached lock acquisition attempt"
            # Brief yield so the OS enters the blocking flock syscall before asserting exclusion
            time.sleep(0.15)
            assert p2.is_alive(), "Second worker exited unexpectedly while lock was held"
            assert ready_q.empty(), "Second OS process acquired lock while first process still held it!"
            release_evt.set()
            assert ready_q.get(timeout=15.0) == "proc_two"
        finally:
            release_evt.set()
            p1_timed_out, p1_exit = _cleanup_subprocess(p1, timeout=15.0)
            p2_timed_out, p2_exit = _cleanup_subprocess(p2, timeout=15.0)
            if not err_q.empty():
                worker_err = err_q.get()
            for q in (ready_q, err_q):
                q.close()
                q.join_thread()

        assert not p1_timed_out, "First lock worker timed out and had to be terminated"
        assert not p2_timed_out, "Second lock worker timed out and had to be terminated"
        assert p1_exit == 0 and p2_exit == 0, f"Unexpected worker exit codes: p1={p1_exit}, p2={p2_exit}"
        assert worker_err is None, worker_err

        final_data = json.loads((Path(tmpdir) / ".pending_vector_deletes.json").read_text(encoding="utf-8"))
        assert "proc_one" in final_data and "proc_two" in final_data


def test_windows_msvcrt_lock_protocol_and_fail_closed():
    """Verify Windows msvcrt locking contract (init byte, retry, unlock on error, fail-closed)."""
    with tempfile.TemporaryDirectory() as tmpdir:
        lock_file_path = Path(tmpdir) / ".test_win.lock"
        calls: list[tuple] = []
        attempts = {"n": 0}

        def _fake_locking(fd, mode, nbytes):
            calls.append((mode, nbytes))
            if mode == 2:  # LK_NBLCK
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise OSError("locked by another process")

        fake_msvcrt = SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0, locking=_fake_locking)

        with (
            patch.object(chroma_mod, "fcntl", None),
            patch.object(chroma_mod, "msvcrt", fake_msvcrt),
        ):
            with open(lock_file_path, "a+b") as lf:
                backend = chroma_mod._acquire_interprocess_lock(lf, lock_timeout_seconds=1.0)
                assert backend == "msvcrt"
                # 1-byte initialization occurred
                lf.seek(0, os.SEEK_END)
                assert lf.tell() >= 1
                chroma_mod._release_interprocess_lock(lf, backend)

            assert attempts["n"] == 2
            assert (2, 1) in calls and (0, 1) in calls

        # Timeout raises TimeoutError cleanly when lock remains contended
        def _always_locked(_fd, _mode, _nbytes):
            raise OSError("contended")

        busy_msvcrt = SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0, locking=_always_locked)
        with (
            patch.object(chroma_mod, "fcntl", None),
            patch.object(chroma_mod, "msvcrt", busy_msvcrt),
        ):
            with open(lock_file_path, "a+b") as lf:
                try:
                    chroma_mod._acquire_interprocess_lock(lf, lock_timeout_seconds=0.1)
                    raise AssertionError("Expected TimeoutError")
                except TimeoutError:
                    pass

        # Fail closed when neither fcntl nor msvcrt is available (never silent threading fallback)
        with (
            patch.object(chroma_mod, "fcntl", None),
            patch.object(chroma_mod, "msvcrt", None),
        ):
            with open(lock_file_path, "a+b") as lf:
                try:
                    chroma_mod._acquire_interprocess_lock(lf)
                    raise AssertionError("Expected RuntimeError when no OS lock backend exists")
                except RuntimeError as err:
                    assert "interprocess" in str(err).lower()


def test_chroma_concurrent_instance_delete_and_list_preserve_active():
    with tempfile.TemporaryDirectory() as tmpdir:
        with patch.object(settings, "CHROMADB_DIR", tmpdir):
            s1 = ChromaVectorStore()
            s2 = ChromaVectorStore()
            try:
                keep = s1.get_or_create_collection("keep_w4b8")
                keep.add(ids=["k1"], embeddings=[[0.1, 0.2, 0.3]], documents=["KEEP_W4B8"])
                drop = s1.get_or_create_collection("drop_w4b8")
                drop.add(ids=["d1"], embeddings=[[0.4, 0.5, 0.6]], documents=["DROP_W4B8"])

                errors: list[Exception] = []

                def _worker(store, idx):
                    try:
                        if idx % 2 == 0:
                            assert store.delete_collection("drop_w4b8") is True
                        else:
                            store.list_pending_deletes()
                    except Exception as exc:
                        errors.append(exc)

                threads = [
                    threading.Thread(target=_worker, args=(s1 if i % 2 == 0 else s2, i))
                    for i in range(4)
                ]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=10.0)
                assert not errors, errors
                assert s1.count_vectors("keep_w4b8") == 1
                assert "drop_w4b8" not in s1.list_pending_deletes()
            finally:
                for s in (s1, s2):
                    if s.client is not None:
                        close_fn = getattr(s.client, "close", None)
                        if callable(close_fn):
                            close_fn()


if __name__ == "__main__":
    tests = [
        test_wave4b8_uses_isolated_database,
        test_auto_summary_closes_db_before_model_call_and_persists,
        test_auto_summary_model_failure_and_concurrent_deletion_and_isolation,
        test_posix_multiprocess_registry_lock_prevents_lost_updates,
        test_windows_msvcrt_lock_protocol_and_fail_closed,
        test_chroma_concurrent_instance_delete_and_list_preserve_active,
    ]
    skip_exc_types: tuple[type[BaseException], ...] = ()
    try:
        import pytest as _pytest

        skip_exc_types = (_pytest.skip.Exception,)
    except ImportError:
        pass

    passed = 0
    skipped = 0
    for fn in tests:
        print(f"--- Running {fn.__name__} ---")
        try:
            outcome = fn()
        except skip_exc_types as exc:
            skipped += 1
            print(f"⊘ {fn.__name__} SKIPPED ({exc})")
            continue
        if isinstance(outcome, str) and outcome.startswith("SKIPPED"):
            skipped += 1
            print(f"⊘ {fn.__name__} {outcome}")
        else:
            passed += 1
            print(f"✓ {fn.__name__} PASSED")
    print(f"\nALL {passed} WAVE 4B-8 TESTS PASSED ({skipped} skipped)!")
