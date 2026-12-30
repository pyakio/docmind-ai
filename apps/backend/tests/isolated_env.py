"""Shared isolated temporary database and storage setup for backend tests.

Must be invoked before importing any `app.*` module that initializes global
settings, SQLAlchemy engines, ChromaDB clients, or upload directories.
"""

import atexit
import os
import secrets
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Optional

_ENV_KEYS = (
    "DATABASE_URL",
    "CHROMADB_DIR",
    "UPLOAD_DIR",
    "SECRET_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
)
_ACTIVE_STATE: dict = {
    "temp_dir": None,
    "db_path": None,
    "chroma_dir": None,
    "upload_dir": None,
    "original_env": None,
    "atexit_registered": False,
}


def setup_isolated_test_env() -> Path:
    """Configure temporary SQLite, ChromaDB, and upload paths before importing `app.*`.

    Idempotent within a single Python process so running multiple test modules
    together (e.g., under pytest) shares one clean isolated temp environment and
    never mutates `data/docmind.db`.
    """
    existing = _ACTIVE_STATE["temp_dir"]
    if existing is not None:
        return Path(existing)

    # Guard against accidental late setup after app modules already bound global engines
    already_loaded = [m for m in ("app.core.config", "app.db.session", "app.main") if m in sys.modules]
    if already_loaded:
        raise RuntimeError(
            "setup_isolated_test_env() must run before importing application modules. "
            f"Already imported: {', '.join(already_loaded)}"
        )

    temp_root = Path(tempfile.mkdtemp(prefix="docmind_test_"))
    db_path = temp_root / "docmind_test.db"
    chroma_dir = temp_root / "chromadb"
    upload_dir = temp_root / "uploads"
    chroma_dir.mkdir(parents=True, exist_ok=True)
    upload_dir.mkdir(parents=True, exist_ok=True)

    original_env = {k: os.environ.get(k) for k in _ENV_KEYS}

    os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"
    os.environ["CHROMADB_DIR"] = str(chroma_dir)
    os.environ["UPLOAD_DIR"] = str(upload_dir)
    # Explicit per-process test-only SECRET_KEY (never a hardcoded secret)
    os.environ["SECRET_KEY"] = secrets.token_urlsafe(48)
    # Prevent tests from invoking external paid embedding APIs even if keys are present in env or .env
    os.environ["OPENAI_API_KEY"] = ""
    os.environ["GEMINI_API_KEY"] = ""

    # Clear keys on the loaded Settings instance too (env_ignore_empty=True would otherwise fall back to .env)
    from app.core.config import settings as _test_settings

    _test_settings.OPENAI_API_KEY = ""
    _test_settings.GEMINI_API_KEY = ""

    _ACTIVE_STATE["temp_dir"] = str(temp_root)
    _ACTIVE_STATE["db_path"] = db_path
    _ACTIVE_STATE["chroma_dir"] = chroma_dir
    _ACTIVE_STATE["upload_dir"] = upload_dir
    _ACTIVE_STATE["original_env"] = original_env

    if not _ACTIVE_STATE["atexit_registered"]:
        atexit.register(cleanup_isolated_test_env)
        _ACTIVE_STATE["atexit_registered"] = True

    return temp_root


def get_isolated_db_path() -> Optional[Path]:
    """Return the active isolated test SQLite database path, if configured."""
    return _ACTIVE_STATE["db_path"]


def cleanup_isolated_test_env() -> None:
    """Dispose test SQLAlchemy engine, remove temporary files, and restore os.environ."""
    temp_dir = _ACTIVE_STATE["temp_dir"]
    if temp_dir is None:
        return

    # Dispose SQLAlchemy engine if it was imported so SQLite handles are released
    session_mod = sys.modules.get("app.db.session")
    if session_mod is not None and hasattr(session_mod, "engine"):
        try:
            session_mod.engine.dispose()
        except Exception:
            pass

    original_env = _ACTIVE_STATE["original_env"] or {}
    for key, val in original_env.items():
        if val is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = val

    shutil.rmtree(temp_dir, ignore_errors=True)

    _ACTIVE_STATE["temp_dir"] = None
    _ACTIVE_STATE["db_path"] = None
    _ACTIVE_STATE["chroma_dir"] = None
    _ACTIVE_STATE["upload_dir"] = None
    _ACTIVE_STATE["original_env"] = None
