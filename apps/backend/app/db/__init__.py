"""Database layer for DocMind AI.

Provides declarative models, base declarative class, engine, and session management.
"""

from app.db.base import Base, utc_now
from app.db.session import engine, SessionLocal, init_db, get_db
from app.db.models import User, ConversationThread, Document, ChatMessage

__all__ = [
    "Base",
    "utc_now",
    "engine",
    "SessionLocal",
    "init_db",
    "get_db",
    "User",
    "ConversationThread",
    "Document",
    "ChatMessage",
]
