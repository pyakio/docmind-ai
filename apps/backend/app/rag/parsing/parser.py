import os
import re
import time
import zipfile
import zlib
import pypdf
import docx
from PIL import Image
import pytesseract
from app.core.config import settings
from app.rag.prompts.ocr import build_ocr_image_header, build_ocr_visual_header
from app.core.logging import get_logger, sanitize_log_value

logger = get_logger(__name__)

_DOCX_STREAM_CHUNK_BYTES = 64 * 1024  # 64 KB bounded streaming buffer
_NESTED_ARCHIVE_EXTENSIONS = (".zip", ".7z", ".rar", ".tar", ".gz", ".tgz", ".bz2", ".xz")
# Only STORED and DEFLATED are permitted; CPython's ZipExtFile._read1() passes an
# output limit for DEFLATE only, whereas LZMA/BZIP2 can allocate unbounded memory
# in a single decompress() call before post-read size/ratio checks run (CWE-409).
_ALLOWED_DOCX_COMPRESS_TYPES = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})


def _validate_docx_archive(file_path: str) -> None:
    """Validate a DOCX ZIP container via bounded streaming decompression before parsing.

    Protects against ZIP bombs (CWE-409), spoofed ZipInfo.file_size metadata,
    encrypted entries, nested archive payloads, and malformed containers without
    buffering the full archive or expanded contents in memory.
    """
    max_entries = settings.MAX_DOCX_ENTRIES
    max_entry_bytes = settings.MAX_DOCX_ENTRY_BYTES
    max_total_bytes = settings.MAX_DOCX_TOTAL_BYTES
    max_ratio = settings.MAX_DOCX_COMPRESSION_RATIO
    ratio_min_bytes = settings.MAX_DOCX_RATIO_MIN_BYTES

    if not zipfile.is_zipfile(file_path):
        raise ValueError("Uploaded DOCX file is not a valid ZIP archive.")

    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            infos = zf.infolist()
            if len(infos) > max_entries:
                raise ValueError(
                    f"DOCX archive exceeds maximum allowed entry count ({max_entries})."
                )

            total_expanded = 0
            for info in infos:
                if info.is_dir():
                    continue

                if info.flag_bits & 0x1:
                    raise ValueError("Encrypted DOCX archive entries are not supported.")

                normalized_name = (info.filename or "").replace("\\", "/")
                name_lower = normalized_name.lower()
                if name_lower.endswith(_NESTED_ARCHIVE_EXTENSIONS):
                    raise ValueError("Nested archive entries inside DOCX are not permitted.")

                # Fast pre-check only; never trusted without streaming byte count below
                if info.file_size < 0 or info.compress_size < 0:
                    raise ValueError("DOCX archive contains invalid entry size metadata.")
                if info.file_size > max_entry_bytes:
                    raise ValueError(
                        f"DOCX entry exceeds maximum allowed uncompressed size ({max_entry_bytes} bytes)."
                    )

                # Reject LZMA, BZIP2, and any unsupported compression method BEFORE opening/reading
                if info.compress_type not in _ALLOWED_DOCX_COMPRESS_TYPES:
                    raise ValueError(
                        f"Unsupported DOCX compression method ({info.compress_type}). "
                        "Only STORED and DEFLATED entries are permitted."
                    )

                entry_bytes = 0
                with zf.open(info, "r") as member:
                    while True:
                        chunk = member.read(_DOCX_STREAM_CHUNK_BYTES)
                        if not chunk:
                            break
                        chunk_len = len(chunk)
                        entry_bytes += chunk_len
                        total_expanded += chunk_len

                        if entry_bytes > max_entry_bytes:
                            raise ValueError(
                                f"DOCX entry exceeds maximum allowed uncompressed size ({max_entry_bytes} bytes)."
                            )
                        if total_expanded > max_total_bytes:
                            raise ValueError(
                                f"DOCX archive exceeds maximum allowed total uncompressed size ({max_total_bytes} bytes)."
                            )
                        if entry_bytes > ratio_min_bytes and (
                            info.compress_size == 0
                            or (entry_bytes / info.compress_size) > max_ratio
                        ):
                            raise ValueError(
                                f"DOCX entry exceeds maximum allowed compression ratio ({max_ratio}:1)."
                            )
    except ValueError:
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, EOFError, RuntimeError, OSError) as err:
        raise ValueError(f"Invalid or corrupted DOCX archive ({type(err).__name__}).") from err


class DocumentParser:
    """Production-grade Document Parser and OCR Extractor.

    Supports PDF (up to 1000 pages), validated DOCX, bounded TXT/MD, and OCR for images.
    Legacy binary .doc files are rejected cleanly rather than routed to python-docx.
    Emits structured text with page boundaries (--- [Page N] ---).
    """

    def extract_text(self, file_path: str) -> str:
        """Extract plain text with clean page markers."""
        if not file_path or not os.path.exists(file_path):
            logger.error(f"[Parser] File path does not exist: '{sanitize_log_value(file_path)}'")
            return ""

        ext = os.path.splitext(file_path)[1].lower()
        safe_basename = sanitize_log_value(os.path.basename(file_path), max_length=160)
        start_time = time.time()
        raw_text = ""
        page_count = 1

        try:
            if ext == ".pdf":
                reader = pypdf.PdfReader(file_path)
                page_count = len(reader.pages)
                max_pages = 1000
                if page_count > max_pages:
                    logger.warning(
                        f"[Parser] PDF '{safe_basename}' has {page_count} pages; capping extraction at {max_pages} pages."
                    )
                logger.info(f"[Parser] Extracting PDF '{safe_basename}' across {min(page_count, max_pages)} page(s)...")

                extracted_pages = []
                for page_num, page in enumerate(reader.pages[:max_pages], start=1):
                    p_text = page.extract_text() or ""
                    clean_p = self.clean_page_text(p_text)
                    if clean_p:
                        extracted_pages.append(f"\n--- [Page {page_num}] ---\n{clean_p}")

                raw_text = "\n".join(extracted_pages)

            elif ext in [".png", ".jpg", ".jpeg", ".webp"]:
                ocr_text = ""
                with Image.open(file_path) as img:
                    width, height = img.size
                    try:
                        ocr_text = pytesseract.image_to_string(img).strip()
                    except Exception as ocr_err:
                        logger.debug(f"[Parser] OCR fallback notice for '{safe_basename}': {ocr_err}")

                filename = os.path.basename(file_path)
                if ocr_text:
                    clean_ocr = self.clean_page_text(ocr_text)
                    raw_text = build_ocr_image_header(filename, clean_ocr)
                else:
                    raw_text = build_ocr_visual_header(filename, width, height)

            elif ext == ".doc":
                logger.warning(
                    f"[Parser] Legacy binary .doc format is not supported for '{safe_basename}'. "
                    "Please convert the file to .docx or .pdf before uploading."
                )
                return ""

            elif ext == ".docx":
                _validate_docx_archive(file_path)
                doc = docx.Document(file_path)
                paragraphs = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
                clean_doc_text = self.clean_page_text("\n\n".join(paragraphs))
                raw_text = f"Document: {os.path.basename(file_path)}\n--- [Page 1] ---\n{clean_doc_text}"

            else:
                max_chars = settings.MAX_TEXT_PARSE_CHARS
                with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read(max_chars + 1)
                if len(content) > max_chars:
                    logger.warning(
                        f"[Parser] Text file '{safe_basename}' exceeds maximum supported length "
                        f"({max_chars} chars); aborting extraction."
                    )
                    return ""
                clean_txt = self.clean_page_text(content)
                raw_text = f"Document: {os.path.basename(file_path)}\n--- [Page 1] ---\n{clean_txt}"

            elapsed_ms = round((time.time() - start_time) * 1000, 2)
            logger.info(
                f"TEXT EXTRACTION | chars={len(raw_text)} | pages={page_count} | time_ms={elapsed_ms}"
            )
            return raw_text.strip()

        except Exception as e:
            logger.error(f"[Parser] Error extracting text from '{safe_basename}': {e}", exc_info=True)
            return ""

    def clean_page_text(self, text: str, *, enforce_limit: bool = True) -> str:
        """OCR cleanup & text normalization: removes headers/footers and fixes line breaks."""
        if not text:
            return ""

        if enforce_limit:
            max_chars = settings.MAX_TEXT_PARSE_CHARS
            if len(text) > max_chars:
                raise ValueError(
                    f"Text input exceeds maximum supported processing length ({max_chars} chars)."
                )

        # Remove repetitive header/footer page count patterns (e.g. "Page 1 of 12")
        cleaned = re.sub(r"(?i)page\s+\d+\s+of\s+\d+", "", text)

        # Consolidate multiple spaces and blank lines
        cleaned = re.sub(r"[ \t]+", " ", cleaned)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)

        # Fix broken hyphenated line breaks from OCR in linear O(n) time (no backtracking)
        cleaned = re.sub(r"(?<=\w)-\n(?=\w)", "", cleaned)

        return cleaned.strip()

document_parser = DocumentParser()
