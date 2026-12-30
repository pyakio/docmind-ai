"""Database compatibility layer.

Re-exports core SQLAlchemy objects from app.db.base and app.db.session
for seamless backward-compatibility across existing modules and tests.
"""

from app.db.base import Base, utc_now
from app.db.session import engine, SessionLocal, init_db, get_db

__all__ = [
    "Base",
    "utc_now",
    "engine",
    "SessionLocal",
    "init_db",
    "get_db",
]
