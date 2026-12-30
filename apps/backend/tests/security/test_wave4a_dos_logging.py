"""Regression tests for Wave 4A DoS & Input Safety Hardening.

Covers:
1. DOCX ZIP expansion protection (CWE-409):
   - Legitimate DOCX with headings, paragraphs, tables, headers, and image passes.
   - Entry count limit, per-entry expanded bytes, total expanded bytes, compression ratio.
   - Spoofed ZipInfo.file_size metadata caught by streaming byte counter.
   - Encrypted entries, nested archives, malformed/non-ZIP, and legacy binary .doc rejected safely.
   - docx.Document() is never called after failed validation.
2. Regex Denial of Service protection (CWE-1333):
   - Linear-time hyphenation cleanup in parser.py.
   - Horizontal-only indentation matching in chunker.py list classifier.
   - Bounded linear-time quoted-term scanner in analyzer.py.
   - Plain-text / Markdown max processing length enforcement.
3. Log Injection protection (CWE-117):
   - SanitizingFormatter escapes CR/LF/ANSI/control chars and prefixes traceback lines.
   - User questions logged as bounded sanitized previews (never unrestricted raw text).
   - Filename and exception message injection cannot forge separate log records.
   - Strict provider & model allowlist enforcement in both ChatQueryRequest and MultiLLMRouter.
"""

import io
import logging
import os
import re
import struct
import sys
import tempfile
import time
import uuid
import zipfile
from pathlib import Path
from unittest.mock import patch

import docx
from fastapi.testclient import TestClient
from pydantic import ValidationError

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.core.config import PROJECT_ROOT, settings
from app.core.logging import LOG_FORMAT, SanitizingFormatter, preview_log_text, sanitize_log_value
from app.core.security import create_access_token, get_password_hash
from app.db.models import User
from app.db.session import SessionLocal
from app.main import app
from app.rag.chunking.chunker import chunker_service
from app.rag.generation.router import llm_router_service
from app.rag.parsing.parser import _validate_docx_archive, document_parser
from app.rag.pipeline.engine import rag_engine
from app.rag.query.analyzer import query_understanding_engine
from app.schemas.chat import ChatQueryRequest

client = TestClient(app)


def _create_user_token() -> str:
    db = SessionLocal()
    try:
        user = User(
            full_name="Wave4A Tester",
            email=f"w4a_{uuid.uuid4().hex[:8]}@example.com",
            hashed_password=get_password_hash("StrongPassword123!"),
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return create_access_token(subject=user.id, token_version=int(user.token_version or 0))
    finally:
        db.close()


def _make_spoofed_zip_bytes(entry_name: str, payload: bytes, spoofed_uncompressed_size: int) -> bytes:
    """Create a valid ZIP then patch declared uncompressed size in local + central headers."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(entry_name, payload)
    raw = bytearray(buf.getvalue())

    # Local file header signature PK\x03\x04 -> uncompressed size is uint32 at offset +22
    lfh = raw.find(b"PK\x03\x04")
    assert lfh != -1
    struct.pack_into("<I", raw, lfh + 22, spoofed_uncompressed_size)

    # Central directory header signature PK\x01\x02 -> uncompressed size is uint32 at offset +24
    cdh = raw.find(b"PK\x01\x02")
    assert cdh != -1
    struct.pack_into("<I", raw, cdh + 24, spoofed_uncompressed_size)

    return bytes(raw)


def test_wave4a_uses_isolated_database():
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    prod_db = (PROJECT_ROOT / "data" / "docmind.db").resolve()
    configured_db = Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve()
    assert configured_db == isolated_db.resolve()
    assert configured_db != prod_db


def test_valid_docx_with_tables_headers_and_image_passes():
    with tempfile.TemporaryDirectory() as tmpdir:
        path = os.path.join(tmpdir, "legit.docx")
        d = docx.Document()
        d.sections[0].header.paragraphs[0].text = "Quarterly Financial Header"
        d.add_heading("Executive Summary", level=1)
        d.add_paragraph("Revenue grew strongly across all regions.\nSecond line.")
        table = d.add_table(rows=2, cols=2)
        table.cell(0, 0).text = "Metric"
        table.cell(0, 1).text = "Value"
        table.cell(1, 0).text = "ARR"
        table.cell(1, 1).text = "$10M"
        # Minimal valid 1x1 PNG image generated via Pillow
        from PIL import Image as PILImage

        png_buf = io.BytesIO()
        PILImage.new("RGB", (1, 1), color=(255, 255, 255)).save(png_buf, format="PNG")
        png_buf.seek(0)
        d.add_picture(png_buf)
        d.save(path)

        _validate_docx_archive(path)
        extracted = document_parser.extract_text(path)
        assert "Executive Summary" in extracted
        assert "Revenue grew strongly" in extracted


def test_docx_entry_count_limit_rejected_without_calling_docx():
    with tempfile.TemporaryDirectory() as tmpdir:
        path = os.path.join(tmpdir, "many_entries.docx")
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
            for i in range(12):
                zf.writestr(f"word/part_{i}.xml", b"<p/>")

        with (
            patch.object(settings, "MAX_DOCX_ENTRIES", 10),
            patch("app.rag.parsing.parser.docx.Document") as mock_doc,
        ):
            assert document_parser.extract_text(path) == ""
            mock_doc.assert_not_called()


def test_docx_per_entry_and_total_limits_enforced():
    with tempfile.TemporaryDirectory() as tmpdir:
        # Per-entry limit
        p_entry = os.path.join(tmpdir, "big_entry.docx")
        with zipfile.ZipFile(p_entry, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("word/document.xml", b"X" * 200_000)

        with (
            patch.object(settings, "MAX_DOCX_ENTRY_BYTES", 100_000),
            patch.object(settings, "MAX_DOCX_TOTAL_BYTES", 500_000),
            patch("app.rag.parsing.parser.docx.Document") as mock_doc,
        ):
            assert document_parser.extract_text(p_entry) == ""
            mock_doc.assert_not_called()

        # Total expanded limit (each entry individually under per-entry limit)
        p_total = os.path.join(tmpdir, "big_total.docx")
        with zipfile.ZipFile(p_total, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("word/a.xml", b"A" * 80_000)
            zf.writestr("word/b.xml", b"B" * 80_000)
            zf.writestr("word/c.xml", b"C" * 80_000)

        with (
            patch.object(settings, "MAX_DOCX_ENTRY_BYTES", 100_000),
            patch.object(settings, "MAX_DOCX_TOTAL_BYTES", 200_000),
            patch("app.rag.parsing.parser.docx.Document") as mock_doc,
        ):
            assert document_parser.extract_text(p_total) == ""
            mock_doc.assert_not_called()


def test_docx_compression_ratio_limit_enforced():
    with tempfile.TemporaryDirectory() as tmpdir:
        path = os.path.join(tmpdir, "ratio_bomb.docx")
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            # Highly compressible zeros (ratio far above 20:1)
            zf.writestr("word/document.xml", b"\x00" * 512_000)

        with (
            patch.object(settings, "MAX_DOCX_RATIO_MIN_BYTES", 16_384),
            patch.object(settings, "MAX_DOCX_COMPRESSION_RATIO", 20),
            patch("app.rag.parsing.parser.docx.Document") as mock_doc,
        ):
            assert document_parser.extract_text(path) == ""
            mock_doc.assert_not_called()


def test_docx_spoofed_metadata_cannot_bypass_streaming_limits():
    with tempfile.TemporaryDirectory() as tmpdir:
        path = os.path.join(tmpdir, "spoofed.docx")
        raw = _make_spoofed_zip_bytes("word/document.xml", b"S" * 200_000, spoofed_uncompressed_size=10)
        Path(path).write_bytes(raw)

        with (
            patch.object(settings, "MAX_DOCX_ENTRY_BYTES", 64_000),
            patch.object(settings, "MAX_DOCX_TOTAL_BYTES", 500_000),
            patch("app.rag.parsing.parser.docx.Document") as mock_doc,
        ):
            assert document_parser.extract_text(path) == ""
            mock_doc.assert_not_called()

        # Also prove our streaming byte counter catches spoofed metadata even if zipfile yields more bytes
        p_valid = os.path.join(tmpdir, "stream_spoof.docx")
        with zipfile.ZipFile(p_valid, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("word/document.xml", b"small")

        real_open = zipfile.ZipFile.open

        class _OverExpandingStream:
            def __init__(self):
                self._remaining = 100_000

            def read(self, n=-1):
                if self._remaining <= 0:
                    return b""
                take = min(n if n > 0 else 65536, self._remaining)
                self._remaining -= take
                return b"X" * take

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        with (
            patch.object(settings, "MAX_DOCX_ENTRY_BYTES", 64_000),
            patch.object(zipfile.ZipFile, "open", lambda _self, _info, _mode="r": _OverExpandingStream()),
            patch("app.rag.parsing.parser.docx.Document") as mock_doc,
        ):
            try:
                _validate_docx_archive(p_valid)
                raise AssertionError("Expected ValueError from streaming byte limit")
            except ValueError as err:
                assert "uncompressed size" in str(err)
            assert document_parser.extract_text(p_valid) == ""
            mock_doc.assert_not_called()
        _ = real_open


def test_docx_encrypted_nested_malformed_nonzip_and_legacy_doc():
    with tempfile.TemporaryDirectory() as tmpdir:
        # Encrypted flag bit set in local + central headers
        p_enc = os.path.join(tmpdir, "encrypted.docx")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("word/document.xml", b"<p>secret</p>")
        raw = bytearray(buf.getvalue())
        cdh = raw.find(b"PK\x01\x02")
        lfh = raw.find(b"PK\x03\x04")
        raw[cdh + 8] |= 0x1
        raw[lfh + 6] |= 0x1
        Path(p_enc).write_bytes(bytes(raw))

        # Nested zip archive
        p_nested = os.path.join(tmpdir, "nested.docx")
        with zipfile.ZipFile(p_nested, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("word/embeddings/inner.zip", b"PK\x03\x04dummy")

        # Non-zip bytes
        p_nonzip = os.path.join(tmpdir, "fake.docx")
        Path(p_nonzip).write_bytes(b"definitely not a zip archive")

        # Truncated malformed zip
        p_malformed = os.path.join(tmpdir, "malformed.docx")
        Path(p_malformed).write_bytes(raw[:40])

        # Legacy binary .doc (OLE2 signature)
        p_doc = os.path.join(tmpdir, "legacy.doc")
        Path(p_doc).write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64)

        with patch("app.rag.parsing.parser.docx.Document") as mock_doc:
            for bad_path in (p_enc, p_nested, p_nonzip, p_malformed, p_doc):
                assert document_parser.extract_text(bad_path) == "", bad_path
            mock_doc.assert_not_called()


def test_regex_safety_and_behavior():
    # 1. Hyphenation cleanup equivalence + linear behavior
    assert document_parser.clean_page_text("com-\nmunication is key") == "communication is key"
    assert document_parser.clean_page_text("multi-line\ntest") == "multi-line\ntest"
    assert document_parser.clean_page_text("end-\n") == "end-"
    assert document_parser.clean_page_text("-\nstart") == "-\nstart"

    parser_src = (PROJECT_ROOT / "apps" / "backend" / "app" / "rag" / "parsing" / "parser.py").read_text(
        encoding="utf-8"
    )
    assert r"(\w+)-\n(\w+)" not in parser_src
    assert r"(?<=\w)-\n(?=\w)" in parser_src

    t0 = time.monotonic()
    long_word = "a" * 200_000
    assert document_parser.clean_page_text(long_word) == long_word
    assert (time.monotonic() - t0) < 2.0

    # 2. List classification uses horizontal-only whitespace and preserves behavior
    chunker_src = (PROJECT_ROOT / "apps" / "backend" / "app" / "rag" / "chunking" / "chunker.py").read_text(
        encoding="utf-8"
    )
    assert r"^\s*[-*•\d\.]+\s+" not in chunker_src
    assert r"^[ \t]*[-*•\d.]+\s+" in chunker_src
    assert chunker_service._classify_content_type("- item one\n- item two") == "list"
    assert chunker_service._classify_content_type("  * bullet") == "list"
    assert chunker_service._classify_content_type("1. numbered") == "list"
    assert chunker_service._classify_content_type("\t• bullet") == "list"

    t1 = time.monotonic()
    assert chunker_service._classify_content_type("body text\n" + "\n" * 100_000 + "tail") == "paragraph"
    assert (time.monotonic() - t1) < 2.0

    # 3. Quoted-term extraction exact equivalence + linear bound
    samples = [
        'Compare "alpha beta" and "gamma"',
        'Unclosed "quote here',
        'Empty "" quotes and ""foo" end',
        "No quotes at all",
        '"""""',
    ]
    for sample in samples:
        assert query_understanding_engine._extract_quoted_terms(sample) == re.findall(r'"([^"]+)"', sample)

    t2 = time.monotonic()
    assert query_understanding_engine._extract_quoted_terms('"' * 50_000) == []
    assert (time.monotonic() - t2) < 1.0


def test_large_txt_and_md_inputs_rejected_safely():
    with tempfile.TemporaryDirectory() as tmpdir:
        p_ok = os.path.join(tmpdir, "ok.txt")
        Path(p_ok).write_text("Small valid document text.")
        p_big_txt = os.path.join(tmpdir, "big.txt")
        Path(p_big_txt).write_text("A" * 2048)
        p_big_md = os.path.join(tmpdir, "big.md")
        Path(p_big_md).write_text("# Heading\n" + ("B" * 2048))

        p_exact = os.path.join(tmpdir, "exact.txt")
        Path(p_exact).write_text("E" * 1024)

        with patch.object(settings, "MAX_TEXT_PARSE_CHARS", 1024):
            assert "Small valid document text." in document_parser.extract_text(p_ok)
            exact_extracted = document_parser.extract_text(p_exact)
            assert len(exact_extracted) > 1024  # includes Document: + --- [Page 1] --- header
            exact_chunks = chunker_service.create_chunks(exact_extracted, source_filename="exact.txt")
            assert len(exact_chunks) >= 1
            assert document_parser.extract_text(p_big_txt) == ""
            assert document_parser.extract_text(p_big_md) == ""
            try:
                document_parser.clean_page_text("C" * 2048)
                raise AssertionError("Expected ValueError for oversized direct clean_page_text call")
            except ValueError:
                pass


def test_log_injection_sanitizing_formatter_and_tracebacks():
    formatter = SanitizingFormatter(LOG_FORMAT)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(formatter)

    test_logger = logging.getLogger("test_w4a_log_inj")
    test_logger.handlers.clear()
    test_logger.propagate = False
    test_logger.setLevel(logging.INFO)
    test_logger.addHandler(handler)

    forged_msg = "user query\r\n2026-12-23 00:00:00 | INFO     | forged:line:1 - FAKE_ENTRY\x1b[31mRED\x1b[0m"
    test_logger.info(forged_msg)
    output = stream.getvalue()
    lines = output.splitlines()
    assert len(lines) == 1, f"Expected single log line, got: {lines}"
    assert "\\r\\n" in lines[0]
    assert "\\x1b[31m" in lines[0]
    assert "\x1b" not in output

    # Exception message with injected newline must not start an unprefixed forged log line
    stream.seek(0)
    stream.truncate(0)
    try:
        raise RuntimeError("boom\n2026-12-23 00:00:00 | ERROR    | forged:tb:1 - FAKE_EXC\x1b[33m")
    except RuntimeError:
        test_logger.error("Handling failure", exc_info=True)

    exc_lines = stream.getvalue().splitlines()
    assert len(exc_lines) >= 2
    assert "\x1b" not in stream.getvalue()
    for cont in exc_lines[1:]:
        assert cont.startswith("  | "), f"Unprefixed continuation line could forge log entry: {cont!r}"

    # Preview helper bounds length and escapes controls
    long_q = "secret question\nFORGED " + ("Q" * 200)
    prev = preview_log_text(long_q, max_length=30)
    assert "\n" not in prev
    assert f"({len(long_q)} chars)" in prev
    assert "Q" * 100 not in prev
    assert "\\n" in sanitize_log_value("a\nb")


def test_rag_engine_and_parser_sanitize_logged_user_input():
    captured_records: list[str] = []

    class _CaptureHandler(logging.Handler):
        def __init__(self):
            super().__init__()
            self.setFormatter(SanitizingFormatter(LOG_FORMAT))

        def emit(self, record):
            captured_records.append(self.format(record))

    handler = _CaptureHandler()
    engine_logger = logging.getLogger("app.rag.pipeline.engine")
    parser_logger = logging.getLogger("app.rag.parsing.parser")
    engine_logger.addHandler(handler)
    parser_logger.addHandler(handler)
    try:
        injected_q = "hello\r\n2026-12-23 12:00:00 | INFO | fake - LOG_FORGE " + ("Z" * 200)
        with (
            patch.object(rag_engine.retriever, "retrieve", return_value=[]),
            patch.object(rag_engine.llm_router_service, "generate_response", return_value="ok"),
        ):
            rag_engine.query_document(
                collection_name="col_safe",
                query=injected_q,
                filename="doc\nFORGED.txt",
            )

        document_parser.extract_text("/nonexistent/evil\r\n2026-12-23 | INFO | FORGED.txt")

        assert captured_records
        for entry in captured_records:
            assert len(entry.splitlines()) == 1, f"Forged newline in log entry: {entry!r}"
            assert "Z" * 100 not in entry
    finally:
        engine_logger.removeHandler(handler)
        parser_logger.removeHandler(handler)


def test_model_provider_and_model_name_allowlist():
    # Valid pairs accepted
    assert ChatQueryRequest(question="hi", model_provider="anthropic", model_name="claude-sonnet-5").model_name == "claude-sonnet-5"
    assert ChatQueryRequest(question="hi", model_provider="OpenAI", model_name="gpt-4o").model_provider == "openai"
    assert ChatQueryRequest(question="hi", model_provider="gemini", model_name="gemini-1.5-flash").model_provider == "gemini"
    assert ChatQueryRequest(question="hi", model_name="claude-sonnet-5").model_name == "claude-sonnet-5"
    assert ChatQueryRequest(question="hi", model_provider="gemini").model_provider == "gemini"

    # Invalid / injected / mismatched values rejected by schema
    invalid_cases = [
        {"question": "hi", "model_provider": "openai", "model_name": "gpt-4o\n2026-12-23 | INFO | FORGED"},
        {"question": "hi", "model_provider": "openai", "model_name": "arbitrary-custom-model"},
        {"question": "hi", "model_provider": "openai", "model_name": "claude-sonnet-5"},
        {"question": "hi", "model_provider": "unknown-provider"},
        {"question": "hi", "model_provider": "openai", "model_name": "m" * 65},
    ]
    for case in invalid_cases:
        try:
            ChatQueryRequest(**case)
            raise AssertionError(f"Expected ValidationError for {case!r}")
        except ValidationError:
            pass

    # Direct router call must also reject unvalidated model_name even when provider is valid
    for prov, bad_model in (
        ("openai", "evil-model\nFORGED"),
        ("anthropic", "gpt-4o"),
        ("bogus-provider", "gpt-4o"),
    ):
        try:
            llm_router_service._resolve_provider_and_model(prov, bad_model)
            raise AssertionError(f"Expected ValueError for {(prov, bad_model)!r}")
        except ValueError:
            pass

    # API endpoint rejects forged model_name with 422
    token = _create_user_token()
    resp = client.post(
        "/api/v1/chat/query",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "question": "Hello",
            "model_provider": "openai",
            "model_name": "gpt-4o\nFORGED_LOG",
        },
    )
    assert resp.status_code == 422, resp.text


if __name__ == "__main__":
    tests = [
        test_wave4a_uses_isolated_database,
        test_valid_docx_with_tables_headers_and_image_passes,
        test_docx_entry_count_limit_rejected_without_calling_docx,
        test_docx_per_entry_and_total_limits_enforced,
        test_docx_compression_ratio_limit_enforced,
        test_docx_spoofed_metadata_cannot_bypass_streaming_limits,
        test_docx_encrypted_nested_malformed_nonzip_and_legacy_doc,
        test_regex_safety_and_behavior,
        test_large_txt_and_md_inputs_rejected_safely,
        test_log_injection_sanitizing_formatter_and_tracebacks,
        test_rag_engine_and_parser_sanitize_logged_user_input,
        test_model_provider_and_model_name_allowlist,
    ]
    for fn in tests:
        print(f"--- Running {fn.__name__} ---")
        fn()
        print(f"✓ {fn.__name__} PASSED")
    print(f"\nALL {len(tests)} WAVE 4A DOS & INPUT SAFETY TESTS PASSED!")
