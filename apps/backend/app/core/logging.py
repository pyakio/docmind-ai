import os
import re
import sys
import logging
from pathlib import Path
from typing import Optional
from logging.handlers import RotatingFileHandler

# Centralized log directory: apps/backend/logs/app.log or root logs/
BASE_DIR = Path(__file__).resolve().parent.parent.parent
LOG_DIR = BASE_DIR / "logs"
os.makedirs(LOG_DIR, exist_ok=True)
LOG_FILE_PATH = str(LOG_DIR / "app.log")

# Production log format: Timestamp | Level | Module:Function:Line - Message
LOG_FORMAT = "%(asctime)s | %(levelname)-8s | %(name)s:%(funcName)s:%(lineno)d - %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

# Match C0 control characters (0x00-0x1f), DEL (0x7f), and C1 control characters (0x80-0x9f)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_RECOVERY_TOKEN_FRAGMENT_RE = re.compile(r"(#token=)[^\s'\"&]+", re.IGNORECASE)


def _redact_recovery_tokens(text: str) -> str:
    """Defense-in-depth redaction preventing accidental #token= leakage in log output."""
    return _RECOVERY_TOKEN_FRAGMENT_RE.sub(r"\1[REDACTED]", text)


def _escape_control_char(match: re.Match) -> str:
    ch = match.group(0)
    if ch == "\r":
        return "\\r"
    if ch == "\n":
        return "\\n"
    if ch == "\t":
        return "\\t"
    return f"\\x{ord(ch):02x}"


def _escape_control_chars(text: str) -> str:
    return _CONTROL_CHARS_RE.sub(_escape_control_char, _redact_recovery_tokens(text))


def _escape_control_chars_keep_lf(text: str) -> str:
    """Escape CR, tabs, and terminal/C0/C1 controls while preserving LF for indented tracebacks."""
    return re.sub(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]", _escape_control_char, _redact_recovery_tokens(text))


def sanitize_log_value(value: object, max_length: int = 500) -> str:
    """Escape CR, LF, ANSI/terminal, and control characters for safe single-line logging."""
    raw = "" if value is None else str(value)
    escaped = _escape_control_chars(raw)
    if len(escaped) > max_length:
        return escaped[:max_length] + "..."
    return escaped


def preview_log_text(text: Optional[str], max_length: int = 60) -> str:
    """Return a bounded, control-char-escaped preview plus total length for user text."""
    if not text:
        return "'<empty>' (0 chars)"
    preview = sanitize_log_value(text, max_length=max_length)
    return f"'{preview}' ({len(text)} chars)"


class SanitizingFormatter(logging.Formatter):
    """Formatter preventing log forging (CWE-117) via control-character escaping.

    - Escapes CR/LF/ESC/control characters in formatted messages so every log entry
      occupies exactly one line and attacker input cannot forge new records.
    - Preserves traceback readability while escaping control chars and prefixing every
      continuation line with '  | ' so exception text cannot spoof log prefixes.
    """

    def format(self, record: logging.LogRecord) -> str:
        safe_record = logging.makeLogRecord(record.__dict__)
        safe_record.msg = _escape_control_chars(record.getMessage())
        safe_record.args = None

        exc_info = safe_record.exc_info
        exc_text = safe_record.exc_text
        safe_record.exc_info = None
        safe_record.exc_text = None

        formatted = super().format(safe_record)

        if exc_text is None and exc_info:
            exc_text = self.formatException(exc_info)
        if exc_text:
            sanitized_exc = _escape_control_chars_keep_lf(exc_text)
            indented_lines = [f"  | {line}" for line in sanitized_exc.splitlines()]
            if indented_lines:
                formatted = formatted + "\n" + "\n".join(indented_lines)

        return formatted


def get_logger(name: str = "docmind") -> logging.Logger:
    """Return a standardized logger instance configured with console and rotating file handlers."""
    logger_instance = logging.getLogger(name)

    if not logger_instance.handlers:
        logger_instance.setLevel(logging.INFO)
        formatter = SanitizingFormatter(LOG_FORMAT, datefmt=DATE_FORMAT)

        # 1. Console Handler (stdout)
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setLevel(logging.INFO)
        console_handler.setFormatter(formatter)
        logger_instance.addHandler(console_handler)

        # 2. Rotating File Handler (10MB max, 5 backups)
        file_handler = RotatingFileHandler(
            LOG_FILE_PATH,
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8"
        )
        file_handler.setLevel(logging.INFO)
        file_handler.setFormatter(formatter)
        logger_instance.addHandler(file_handler)

    return logger_instance

logger = get_logger("docmind")
