"""Pure ASGI middleware for pre-multipart request-body size enforcement (CWE-400)."""

import json
from starlette.formparsers import MultiPartException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import settings


class _RequestBodyTooLargeError(MultiPartException):
    """Internal control-flow signal raised when streamed body bytes exceed the limit.

    Subclasses Starlette's MultiPartException so MultiPartParser.parse() catches it
    and immediately closes all partially spooled SpooledTemporaryFile objects instead
    of leaving them open until garbage collection.
    """

    def __init__(self, message: str = "Request body exceeds maximum allowed upload size."):
        Exception.__init__(self, message)
        self.message = message


class _UploadDisconnectedError(MultiPartException):
    """Internal signal raised when a client disconnects mid-multipart upload.

    Subclasses Starlette's MultiPartException because Starlette 1.3.1's
    MultiPartParser.parse() only cleans up `_files_to_close_on_error` on
    (MultiPartException, OSError), not ClientDisconnect.
    """

    def __init__(self, message: str = "Client disconnected during upload."):
        Exception.__init__(self, message)
        self.message = message


class UploadBodySizeLimitMiddleware:
    """Enforce upload request-body limits before Starlette parses/spools multipart forms.

    Counts actual incoming bytes as ASGI `http.request` chunks arrive without buffering
    the body in memory. Rejects oversized requests with HTTP 413 even when Content-Length
    is missing, malformed, or misleadingly small.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    @staticmethod
    def _is_limited_upload_request(scope: Scope) -> bool:
        if scope.get("type") != "http":
            return False
        if scope.get("method", "").upper() != "POST":
            return False
        upload_path = f"{settings.API_V1_STR.rstrip('/')}/documents/upload"
        request_path = (scope.get("path") or "").rstrip("/")
        return request_path == upload_path

    @staticmethod
    def _max_request_bytes() -> int:
        return int(settings.MAX_UPLOAD_SIZE_BYTES) + int(settings.MAX_UPLOAD_MULTIPART_OVERHEAD_BYTES)

    @staticmethod
    def _is_multipart_request(scope: Scope) -> bool:
        for header_name, header_value in scope.get("headers") or ():
            if header_name.lower() == b"content-type":
                return b"multipart/form-data" in header_value.lower()
        return False

    @staticmethod
    def _parse_content_length(scope: Scope) -> int | None:
        for header_name, header_value in scope.get("headers") or ():
            if header_name.lower() == b"content-length":
                try:
                    parsed = int(header_value.decode("ascii").strip())
                    return parsed if parsed >= 0 else None
                except (UnicodeDecodeError, ValueError):
                    return None
        return None

    @staticmethod
    async def _send_413(send: Send) -> None:
        max_mb = max(1, int(settings.MAX_UPLOAD_SIZE_BYTES) // (1024 * 1024))
        body = json.dumps(
            {"detail": f"Request body exceeds maximum allowed upload size of {max_mb} MB."}
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body, "more_body": False})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self._is_limited_upload_request(scope):
            await self.app(scope, receive, send)
            return

        max_bytes = self._max_request_bytes()

        # Fast-reject declared oversized Content-Length before reading any body bytes.
        # Missing, invalid, or misleadingly small values fall through to streaming counting.
        declared_length = self._parse_content_length(scope)
        if declared_length is not None and declared_length > max_bytes:
            await self._send_413(send)
            return

        received_bytes = 0
        exceeded = False
        disconnected = False
        response_started = False
        sent_413 = False
        is_multipart = self._is_multipart_request(scope)

        async def limited_receive() -> Message:
            nonlocal received_bytes, exceeded, disconnected
            message = await receive()
            msg_type = message.get("type")
            if msg_type == "http.request":
                chunk = message.get("body") or b""
                received_bytes += len(chunk)
                if received_bytes > max_bytes:
                    exceeded = True
                    raise _RequestBodyTooLargeError()
            elif msg_type == "http.disconnect" and is_multipart:
                disconnected = True
                raise _UploadDisconnectedError()
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal response_started, sent_413
            if exceeded and not response_started:
                # FastAPI/Starlette converts MultiPartException into HTTP 400;
                # intercept that converted response and emit the canonical HTTP 413 instead.
                if not sent_413:
                    sent_413 = True
                    await self._send_413(send)
                return
            if disconnected and not response_started:
                # Suppress synthetic HTTP 400 generated solely from disconnect cleanup signal.
                return
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except _RequestBodyTooLargeError:
            if not response_started and not sent_413:
                sent_413 = True
                await self._send_413(send)
        except _UploadDisconnectedError:
            return
