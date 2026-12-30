"""SQLAlchemy Base and common database utilities."""

from datetime import datetime, timezone
from sqlalchemy.orm import declarative_base

Base = declarative_base()

def utc_now() -> datetime:
    """Return timezone-aware current UTC datetime."""
    return datetime.now(timezone.utc)
