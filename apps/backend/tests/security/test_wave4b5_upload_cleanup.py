"""Regression tests for Wave 4B-5 multipart upload temporary-file cleanup hardening.

Verifies deterministic, immediate cleanup (NOT relying on garbage collection) when:
1. An oversized multipart request is interrupted mid-spool (including rolled-over >1MB temp files).
2. Multiple uploaded files exist when a partial parsing failure interrupts the stream.
3. A client disconnects mid-multipart upload.
4. A malformed multipart request fails parsing.
5. Repeated cleanup calls (idempotent close) do not cause secondary failures.
6. Successful multipart uploads remain fully functional and are not closed prematurely.
7. Canonical HTTP 413 response behavior is preserved.
8. Zero temporary file descriptors or rolled-over temp files leak after failure.
"""

import asyncio
import sys
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import Request

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.core.config import PROJECT_ROOT, settings
from app.core.middleware import (
    UploadBodySizeLimitMiddleware,
    _RequestBodyTooLargeError,
    _UploadDisconnectedError,
)
from app.core.security import create_access_token, get_password_hash
from app.db.models import User
from app.db.session import SessionLocal
from app.main import app


def _multipart_chunks(
    boundary: str,
    files: list[tuple[str, str, bytes]],
    chunk_size: int = 256 * 1024,
) -> list[bytes]:
    parts: list[bytes] = []
    for field_name, filename, content in files:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
        )
        for i in range(0, len(content), chunk_size):
            parts.append(content[i : i + chunk_size])
        parts.append(b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return parts


def _make_tracking_spooled_factory(tracked: list):
    real_cls = tempfile.SpooledTemporaryFile

    def _factory(*args, **kwargs):
        f = real_cls(*args, **kwargs)
        tracked.append(f)
        return f

    return _factory


def _build_raw_asgi_upload_app(max_files: int = 5):
    mini = FastAPI()
    mini.add_middleware(UploadBodySizeLimitMiddleware)

    @mini.post("/api/v1/documents/upload")
    async def _upload(request: Request):
        form = await request.form(max_files=max_files)
        items = []
        for k, v in form.multi_items():
            if isinstance(v, UploadFile):
                data = await v.read()
                assert not v.file.closed, "UploadFile was closed prematurely while reading"
                items.append((k, v.filename, len(data)))
        await form.close()
        return {"files": items}

    return mini


async def _run_asgi_request(
    asgi_app,
    boundary: str,
    chunks: list[bytes],
    *,
    send_disconnect_after: int | None = None,
    include_content_length: bool = False,
) -> tuple[int | None, bytes]:
    total_len = sum(len(c) for c in chunks)
    headers = [
        (b"content-type", f"multipart/form-data; boundary={boundary}".encode("ascii")),
    ]
    if include_content_length:
        headers.append((b"content-length", str(total_len).encode("ascii")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/v1/documents/upload",
        "raw_path": b"/api/v1/documents/upload",
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }

    idx = 0
    sent_status: int | None = None
    sent_body = bytearray()

    async def receive():
        nonlocal idx
        if send_disconnect_after is not None and idx >= send_disconnect_after:
            return {"type": "http.disconnect"}
        if idx < len(chunks):
            chunk = chunks[idx]
            idx += 1
            return {"type": "http.request", "body": chunk, "more_body": idx < len(chunks)}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        nonlocal sent_status
        if message["type"] == "http.response.start":
            sent_status = message["status"]
        elif message["type"] == "http.response.body":
            sent_body.extend(message.get("body") or b"")

    await asgi_app(scope, receive, send)
    return sent_status, bytes(sent_body)


def test_wave4b5_uses_isolated_database():
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    prod_db = (PROJECT_ROOT / "data" / "docmind.db").resolve()
    configured_db = Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve()
    assert configured_db == isolated_db.resolve()
    assert configured_db != prod_db


def test_exception_contracts_subclass_multipart_exception():
    err = _RequestBodyTooLargeError()
    assert isinstance(err, MultiPartException)
    assert err.message
    assert str(err) == err.message

    disc = _UploadDisconnectedError()
    assert isinstance(disc, MultiPartException)
    assert disc.message
    assert str(disc) == disc.message


def test_oversized_multipart_rolled_temp_file_closed_immediately_and_returns_413():
    tracked: list[tempfile.SpooledTemporaryFile] = []
    boundary = "wave4b5bound1"
    # Exceed Starlette's 1MB spool_max_size so SpooledTemporaryFile rolls over to a real disk file
    payload = b"A" * (2_000_000)
    chunks = _multipart_chunks(boundary, [("file", "big.txt", payload)], chunk_size=256 * 1024)
    mini = _build_raw_asgi_upload_app()

    with (
        patch("starlette.formparsers.SpooledTemporaryFile", side_effect=_make_tracking_spooled_factory(tracked)),
        patch.object(settings, "MAX_UPLOAD_SIZE_BYTES", 1_500_000),
        patch.object(settings, "MAX_UPLOAD_MULTIPART_OVERHEAD_BYTES", 100_000),
    ):
        status_code, body = asyncio.run(_run_asgi_request(mini, boundary, chunks))

    assert status_code == 413, (status_code, body)
    assert b"exceeds maximum allowed upload size" in body
    assert len(tracked) >= 1, "Expected SpooledTemporaryFile to be created before limit triggered"
    # Must have rolled over to an actual OS temp file on disk and been closed immediately (no GC!)
    assert any(f._rolled for f in tracked), "Expected temp file rollover above 1MB spool threshold"
    for f in tracked:
        assert f.closed, "Partially spooled temp file remained open after HTTP 413 interruption"
        try:
            f.fileno()
            raise AssertionError("Expected ValueError on closed temp file descriptor")
        except ValueError:
            pass
        # Repeated close must be idempotent with no secondary failure
        f.close()
        assert f.closed


def test_multiple_files_partial_failure_closes_all_temp_files():
    tracked: list[tempfile.SpooledTemporaryFile] = []
    boundary = "wave4b5multi"
    file1 = b"B" * (1_200_000)  # rolled to disk (> 1MB spool_max_size)
    file2 = b"C" * (800_000)    # pushes cumulative bytes over limit
    chunks = _multipart_chunks(
        boundary,
        [("file1", "first.txt", file1), ("file2", "second.txt", file2)],
        chunk_size=256 * 1024,
    )
    mini = _build_raw_asgi_upload_app()

    with (
        patch("starlette.formparsers.SpooledTemporaryFile", side_effect=_make_tracking_spooled_factory(tracked)),
        patch.object(settings, "MAX_UPLOAD_SIZE_BYTES", 1_400_000),
        patch.object(settings, "MAX_UPLOAD_MULTIPART_OVERHEAD_BYTES", 100_000),
    ):
        status_code, _ = asyncio.run(_run_asgi_request(mini, boundary, chunks))

    assert status_code == 413
    assert len(tracked) == 2, f"Expected 2 temp files opened before interruption, got {len(tracked)}"
    assert all(f.closed for f in tracked), "Not all temp files were closed after multi-file interruption"
    assert tracked[0]._rolled is True


def test_client_disconnect_mid_multipart_closes_temp_files_immediately():
    tracked: list[tempfile.SpooledTemporaryFile] = []
    boundary = "wave4b5disc"
    payload = b"D" * (1_200_000)
    chunks = _multipart_chunks(boundary, [("file", "drop.txt", payload)], chunk_size=256 * 1024)
    mini = _build_raw_asgi_upload_app()

    with (
        patch("starlette.formparsers.SpooledTemporaryFile", side_effect=_make_tracking_spooled_factory(tracked)),
        patch.object(settings, "MAX_UPLOAD_SIZE_BYTES", 10_000_000),
        patch.object(settings, "MAX_UPLOAD_MULTIPART_OVERHEAD_BYTES", 1_000_000),
    ):
        status_code, _ = asyncio.run(
            _run_asgi_request(mini, boundary, chunks, send_disconnect_after=3)
        )

    assert status_code is None
    assert len(tracked) == 1
    assert tracked[0].closed, "Temp file remained open after client disconnect mid-upload"


def test_malformed_multipart_closes_temp_files_and_returns_400():
    tracked: list[tempfile.SpooledTemporaryFile] = []
    boundary = "wave4b5bad"
    # Valid first file followed by second file exceeding max_files=1 triggers MultiPartException
    chunks = _multipart_chunks(
        boundary,
        [("f1", "a.txt", b"hello"), ("f2", "b.txt", b"world")],
        chunk_size=1024,
    )
    mini = _build_raw_asgi_upload_app(max_files=1)

    with patch("starlette.formparsers.SpooledTemporaryFile", side_effect=_make_tracking_spooled_factory(tracked)):
        status_code, body = asyncio.run(_run_asgi_request(mini, boundary, chunks))

    assert status_code == 400, (status_code, body)
    assert len(tracked) >= 1
    assert all(f.closed for f in tracked)


def test_successful_multipart_upload_and_app_endpoint_remain_functional():
    tracked: list[tempfile.SpooledTemporaryFile] = []
    boundary = "wave4b5ok"
    mini = _build_raw_asgi_upload_app()
    chunks = _multipart_chunks(boundary, [("file", "ok.txt", b"valid upload content")])

    with patch("starlette.formparsers.SpooledTemporaryFile", side_effect=_make_tracking_spooled_factory(tracked)):
        status_code, body = asyncio.run(
            _run_asgi_request(mini, boundary, chunks, include_content_length=True)
        )

    assert status_code == 200, (status_code, body)
    assert b"ok.txt" in body
    assert len(tracked) == 1
    assert tracked[0].closed, "Temp file should be closed cleanly after form.close()"

    # Full app upload endpoint returns 201 for valid small upload and 413 for oversized stream
    db = SessionLocal()
    try:
        tag = uuid.uuid4().hex[:8]
        user = User(
            full_name="Wave 4B5 User",
            email=f"w4b5.{tag}@example.com",
            hashed_password=get_password_hash("StrongPassword!2026"),
            is_active=True,
            password_reset_required=False,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        token = create_access_token(subject=user.id, token_version=0)

        tc = TestClient(app)
        with patch("app.api.v1.endpoints.documents.ingest_document_task"):
            r_ok = tc.post(
                "/api/v1/documents/upload",
                files={"file": ("hello.txt", b"hello world", "text/plain")},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r_ok.status_code == 201, r_ok.text

        # Oversized stream with no Content-Length through full app returns 413 and closes rolled temp file
        app_tracked: list[tempfile.SpooledTemporaryFile] = []
        oversized_chunks = _multipart_chunks(
            "app413", [("file", "huge.txt", b"Z" * 2_000_000)], chunk_size=256 * 1024
        )
        with (
            patch("starlette.formparsers.SpooledTemporaryFile", side_effect=_make_tracking_spooled_factory(app_tracked)),
            patch.object(settings, "MAX_UPLOAD_SIZE_BYTES", 1_500_000),
            patch.object(settings, "MAX_UPLOAD_MULTIPART_OVERHEAD_BYTES", 100_000),
        ):
            sc, body = asyncio.run(
                _run_asgi_request(
                    app,
                    "app413",
                    oversized_chunks,
                    include_content_length=False,
                )
            )
            assert sc == 413, (sc, body)
            assert len(app_tracked) >= 1
            assert any(f._rolled for f in app_tracked)
            assert all(f.closed for f in app_tracked)
    finally:
        db.close()


if __name__ == "__main__":
    tests = [
        test_wave4b5_uses_isolated_database,
        test_exception_contracts_subclass_multipart_exception,
        test_oversized_multipart_rolled_temp_file_closed_immediately_and_returns_413,
        test_multiple_files_partial_failure_closes_all_temp_files,
        test_client_disconnect_mid_multipart_closes_temp_files_immediately,
        test_malformed_multipart_closes_temp_files_and_returns_400,
        test_successful_multipart_upload_and_app_endpoint_remain_functional,
    ]
    for fn in tests:
        print(f"--- Running {fn.__name__} ---")
        fn()
        print(f"✓ {fn.__name__} PASSED")
    print(f"\nALL {len(tests)} WAVE 4B-5 UPLOAD CLEANUP TESTS PASSED!")
