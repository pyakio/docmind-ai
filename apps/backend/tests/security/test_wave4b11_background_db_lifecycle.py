"""Focused lifecycle tests for Wave 4B-11:
Request-scoped DB connection release before FastAPI background ingestion runs.

Uses a real SQLAlchemy QueuePool (including pool_size=1, max_overflow=0) with
checkout/checkin pool event instrumentation and real FastAPI TestClient requests
against an isolated temporary SQLite database.
"""

import io
import sys
import tempfile
import threading
import uuid
from pathlib import Path
from unittest.mock import patch

from fastapi import BackgroundTasks
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.api.deps import get_db
from app.api.v1.endpoints import documents as documents_endpoint
from app.core.config import PROJECT_ROOT, settings
from app.core.security import create_access_token, get_password_hash
from app.db.base import Base
from app.db.models import Document, User
from app.main import app
from app.workers import ingestion_worker


def _build_pooled_env(tmpdir: str, *, pool_size: int = 2, max_overflow: int = 0, pool_timeout: float = 2.0):
    db_path = Path(tmpdir) / f"w4b11_{uuid.uuid4().hex[:8]}.db"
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

    pool_events: list[tuple[str, int]] = []
    active_conns: set[int] = set()
    evt_lock = threading.Lock()

    def _on_checkout(dbapi_conn, conn_record, conn_proxy):
        with evt_lock:
            cid = id(conn_record)
            active_conns.add(cid)
            pool_events.append(("checkout", cid))

    def _on_checkin(dbapi_conn, conn_record):
        with evt_lock:
            cid = id(conn_record)
            active_conns.discard(cid)
            pool_events.append(("checkin", cid))

    event.listen(eng, "checkout", _on_checkout)
    event.listen(eng, "checkin", _on_checkin)

    return eng, PooledSessionLocal, pool_events, active_conns, evt_lock, (_on_checkout, _on_checkin)


def _create_user_and_headers(SessionFactory, label: str = "u"):
    s = SessionFactory()
    try:
        email = f"{label}.{uuid.uuid4().hex[:8]}@example.com"
        user = User(
            full_name=f"User {label}",
            email=email,
            hashed_password=get_password_hash("StrongPass!2026"),
            is_active=True,
            password_reset_required=False,
        )
        s.add(user)
        s.commit()
        s.refresh(user)
        token = create_access_token(subject=str(user.id), token_version=int(user.token_version or 0))
        return user.id, {"Authorization": f"Bearer {token}"}
    finally:
        s.close()


def _with_client(eng, SessionFactory, upload_dir: str, listeners, fn):
    on_checkout, on_checkin = listeners
    req_sessions: list[object] = []

    def _override_get_db():
        db = SessionFactory()
        req_sessions.append(db)
        try:
            yield db
        finally:
            db.close()

    prev_override = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = _override_get_db
    try:
        with (
            patch.object(documents_endpoint, "UPLOAD_DIR", upload_dir),
            patch.object(documents_endpoint, "SessionLocal", SessionFactory),
            patch.object(ingestion_worker, "SessionLocal", SessionFactory),
        ):
            with TestClient(app) as client:
                return fn(client, req_sessions)
    finally:
        if prev_override is not None:
            app.dependency_overrides[get_db] = prev_override
        else:
            app.dependency_overrides.pop(get_db, None)
        event.remove(eng, "checkout", on_checkout)
        event.remove(eng, "checkin", on_checkin)
        eng.dispose()


def test_wave4b11_uses_isolated_database():
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    prod_db = (PROJECT_ROOT / "data" / "docmind.db").resolve()
    configured_db = Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve()
    assert configured_db == isolated_db.resolve()
    assert configured_db != prod_db


def test_a_and_b_connection_released_before_ingestion_and_independent_session():
    """Tests A & B: Pool connection is checked IN before ingestion begins, and worker uses its own session."""
    with tempfile.TemporaryDirectory() as tmpdir:
        eng, SL, pool_events, active_conns, evt_lock, listeners = _build_pooled_env(
            tmpdir, pool_size=2, max_overflow=0
        )
        _, headers = _create_user_and_headers(SL, "ab")
        observed: dict[str, object] = {}

        def _fake_ingest(**kwargs):
            with evt_lock:
                observed["checked_out_at_worker_start"] = len(active_conns)
                observed["pool_checkedout_at_worker_start"] = eng.pool.checkedout()
            worker_db = SL()
            try:
                observed["worker_session_id"] = id(worker_db)
                observed["kwargs"] = kwargs
                # Confirm worker can read the committed Document row on its own session
                row = worker_db.query(Document).filter(Document.id == kwargs["doc_id"]).first()
                assert row is not None and row.status == "processing"
            finally:
                worker_db.close()

        def _run(client, req_sessions):
            with patch.object(documents_endpoint, "ingest_document_task", side_effect=_fake_ingest):
                resp = client.post(
                    "/api/v1/documents/upload",
                    headers=headers,
                    files={"file": ("report.txt", io.BytesIO(b"hello wave 4b11"), "text/plain")},
                )
            assert resp.status_code == 201, resp.text
            assert observed["checked_out_at_worker_start"] == 0, (
                f"Expected 0 checked-out connections at worker start, got {observed}"
            )
            assert observed["pool_checkedout_at_worker_start"] == 0
            assert len(req_sessions) == 1
            assert observed["worker_session_id"] != id(req_sessions[0])
            # Verify only primitive values were passed into background ingestion (no Session / ORM)
            for k, v in observed["kwargs"].items():
                assert isinstance(v, (int, str, float, bool, type(None))), (
                    f"Non-primitive passed to background task: {k}={type(v)}"
                )
            with evt_lock:
                assert len(active_conns) == 0
                assert any(e[0] == "checkout" for e in pool_events)
                assert any(e[0] == "checkin" for e in pool_events)

        _with_client(eng, SL, tmpdir, listeners, _run)


def test_c_constrained_pool_size_one_no_starvation():
    """Test C: With pool_size=1, max_overflow=0, request MUST release before worker opens its session."""
    with tempfile.TemporaryDirectory() as tmpdir:
        eng, SL, _, active_conns, evt_lock, listeners = _build_pooled_env(
            tmpdir, pool_size=1, max_overflow=0, pool_timeout=1.5
        )
        _, headers = _create_user_and_headers(SL, "pool1")
        ingested_ids: list[int] = []

        def _real_db_worker(**kwargs):
            # If request still held the sole pool connection, this immediately raises TimeoutError!
            worker_db = SL()
            try:
                row = worker_db.query(Document).filter(Document.id == kwargs["doc_id"]).first()
                assert row is not None
                row.status = "ready"
                worker_db.commit()
                ingested_ids.append(kwargs["doc_id"])
            finally:
                worker_db.close()

        def _run(client, _req_sessions):
            with patch.object(documents_endpoint, "ingest_document_task", side_effect=_real_db_worker):
                for i in range(3):
                    resp = client.post(
                        "/api/v1/documents/upload",
                        headers=headers,
                        files={"file": (f"doc_{i}.txt", io.BytesIO(f"body {i}".encode()), "text/plain")},
                    )
                    assert resp.status_code == 201, f"Upload {i} failed: {resp.text}"
            assert len(ingested_ids) == 3
            with evt_lock:
                assert len(active_conns) == 0

        _with_client(eng, SL, tmpdir, listeners, _run)


def test_d_slow_ingestion_keeps_request_connection_released():
    """Test D: While background ingestion sleeps/waits, the request DB connection stays checked in."""
    with tempfile.TemporaryDirectory() as tmpdir:
        eng, SL, _, active_conns, evt_lock, listeners = _build_pooled_env(
            tmpdir, pool_size=2, max_overflow=0
        )
        _, headers = _create_user_and_headers(SL, "slow")
        worker_started = threading.Event()
        allow_worker_finish = threading.Event()
        checked_out_while_waiting: dict[str, int] = {}

        def _slow_worker(**kwargs):
            with evt_lock:
                checked_out_while_waiting["before_wait"] = len(active_conns)
            worker_started.set()
            assert allow_worker_finish.wait(timeout=5.0)
            with evt_lock:
                checked_out_while_waiting["after_wait"] = len(active_conns)

        def _run(client, _req_sessions):
            t_err: list[BaseException] = []

            def _do_upload():
                try:
                    with patch.object(documents_endpoint, "ingest_document_task", side_effect=_slow_worker):
                        resp = client.post(
                            "/api/v1/documents/upload",
                            headers=headers,
                            files={"file": ("slow.txt", io.BytesIO(b"slow data"), "text/plain")},
                        )
                        assert resp.status_code == 201, resp.text
                except BaseException as exc:
                    t_err.append(exc)

            t = threading.Thread(target=_do_upload)
            t.start()
            try:
                assert worker_started.wait(timeout=5.0)
                with evt_lock:
                    assert len(active_conns) == 0, f"Connection leaked during slow ingestion: {active_conns}"
            finally:
                allow_worker_finish.set()
                t.join(timeout=5.0)

            assert not t_err, t_err
            assert checked_out_while_waiting == {"before_wait": 0, "after_wait": 0}

        _with_client(eng, SL, tmpdir, listeners, _run)


def test_e_normal_upload_response_and_persistence():
    """Test E: Upload response shape, status 201, DB record, and worker args stay unchanged."""
    with tempfile.TemporaryDirectory() as tmpdir:
        eng, SL, _, active_conns, evt_lock, listeners = _build_pooled_env(tmpdir)
        user_id, headers = _create_user_and_headers(SL, "norm")
        captured: dict[str, object] = {}

        def _capture_worker(**kwargs):
            captured.update(kwargs)

        def _run(client, _req_sessions):
            with patch.object(documents_endpoint, "ingest_document_task", side_effect=_capture_worker):
                resp = client.post(
                    "/api/v1/documents/upload",
                    headers=headers,
                    files={"file": ("notes.txt", io.BytesIO(b"normal content"), "text/plain")},
                )
            assert resp.status_code == 201, resp.text
            body = resp.json()
            assert body["message"] == "Document uploaded and processing started."
            doc_info = body["document"]
            assert doc_info["filename"] == "notes.txt"
            assert doc_info["file_size"] == 14
            assert doc_info["status"] == "processing"
            assert doc_info["vector_collection"] == captured["collection_name"]
            assert doc_info["uploaded_at"]

            check_db = SL()
            try:
                row = check_db.query(Document).filter(Document.id == doc_info["id"]).first()
                assert row is not None
                assert row.user_id == user_id
                assert row.filename == "notes.txt"
                assert row.file_size == 14
            finally:
                check_db.close()
            with evt_lock:
                assert len(active_conns) == 0

        _with_client(eng, SL, tmpdir, listeners, _run)


def test_f_failure_handling_returns_pooled_connections():
    """Test F: Exceptions in create_document or background_tasks.add_task return all connections."""
    with tempfile.TemporaryDirectory() as tmpdir:
        eng, SL, _, active_conns, evt_lock, listeners = _build_pooled_env(
            tmpdir, pool_size=1, max_overflow=0, pool_timeout=1.5
        )
        _, headers = _create_user_and_headers(SL, "fail")

        def _run(client, _req_sessions):
            # 1. create_document fails -> 500, partial file cleaned, connection returned
            with patch.object(
                documents_endpoint.document_service,
                "create_document",
                side_effect=RuntimeError("db write boom"),
            ):
                resp = client.post(
                    "/api/v1/documents/upload",
                    headers=headers,
                    files={"file": ("fail.txt", io.BytesIO(b"boom"), "text/plain")},
                )
            assert resp.status_code == 500
            assert not any(Path(tmpdir).rglob("*_fail.txt")), (
                "Orphaned upload file must be cleaned up even with pool_size=1"
            )
            with evt_lock:
                assert len(active_conns) == 0

            # 2. background_tasks.add_task fails -> connection ALREADY closed before add_task
            checked_out_on_schedule_err: dict[str, int] = {}

            def _boom_add_task(self, *args, **kwargs):
                with evt_lock:
                    checked_out_on_schedule_err["count"] = len(active_conns)
                raise RuntimeError("scheduler unavailable")

            with patch.object(BackgroundTasks, "add_task", _boom_add_task):
                try:
                    client.post(
                        "/api/v1/documents/upload",
                        headers=headers,
                        files={"file": ("sched_fail.txt", io.BytesIO(b"data"), "text/plain")},
                    )
                    raise AssertionError("Expected scheduler error to propagate")
                except RuntimeError as exc:
                    assert "scheduler unavailable" in str(exc)

            assert checked_out_on_schedule_err["count"] == 0
            with evt_lock:
                assert len(active_conns) == 0

        _with_client(eng, SL, tmpdir, listeners, _run)


def test_g_cross_user_isolation_preserved():
    """Test G: User B cannot view, summarize, or delete User A's uploaded document."""
    with tempfile.TemporaryDirectory() as tmpdir:
        eng, SL, _, _, _, listeners = _build_pooled_env(tmpdir)
        _, headers_a = _create_user_and_headers(SL, "usera")
        _, headers_b = _create_user_and_headers(SL, "userb")

        def _run(client, _req_sessions):
            with patch.object(documents_endpoint, "ingest_document_task", return_value=None):
                resp_a = client.post(
                    "/api/v1/documents/upload",
                    headers=headers_a,
                    files={"file": ("secret_a.txt", io.BytesIO(b"user A secret"), "text/plain")},
                )
            assert resp_a.status_code == 201
            doc_id_a = resp_a.json()["document"]["id"]

            assert client.get(f"/api/v1/documents/status/{doc_id_a}", headers=headers_a).status_code == 200
            assert client.get(f"/api/v1/documents/status/{doc_id_a}", headers=headers_b).status_code == 404
            assert client.get(f"/api/v1/documents/auto-summary/{doc_id_a}", headers=headers_b).status_code == 404
            assert client.delete(f"/api/v1/documents/{doc_id_a}", headers=headers_b).status_code == 404

        _with_client(eng, SL, tmpdir, listeners, _run)


if __name__ == "__main__":
    tests = [
        test_wave4b11_uses_isolated_database,
        test_a_and_b_connection_released_before_ingestion_and_independent_session,
        test_c_constrained_pool_size_one_no_starvation,
        test_d_slow_ingestion_keeps_request_connection_released,
        test_e_normal_upload_response_and_persistence,
        test_f_failure_handling_returns_pooled_connections,
        test_g_cross_user_isolation_preserved,
    ]
    for fn in tests:
        fn()
        print(f"✓ {fn.__name__} PASSED")
    print(f"ALL {len(tests)} WAVE 4B-11 TESTS PASSED!")
