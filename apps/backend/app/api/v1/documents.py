"""Compatibility module for documents router.

Provides backward compatibility for existing imports from app.api.v1.documents.
Canonical path: app.api.v1.endpoints.documents
"""

from app.api.v1.endpoints.documents import (
    router,
    upload_document,
    get_document_status,
    get_auto_summary,
    list_documents,
    delete_document,
)

__all__ = [
    "router",
    "upload_document",
    "get_document_status",
    "get_auto_summary",
    "list_documents",
    "delete_document",
]
