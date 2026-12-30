"""Compatibility re-exports for document schemas.

Aliases app.schemas.document for backward compatibility.
"""

from app.schemas.document import (
    DocumentMeta,
    DocumentUploadResponse,
    DocumentStatusResponse,
    DocumentListItem,
)

__all__ = [
    "DocumentMeta",
    "DocumentUploadResponse",
    "DocumentStatusResponse",
    "DocumentListItem",
]
