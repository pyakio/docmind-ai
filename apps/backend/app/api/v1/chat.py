"""Compatibility module for chat router.

Provides backward compatibility for existing imports from app.api.v1.chat.
Canonical path: app.api.v1.endpoints.chat
"""

from app.api.v1.endpoints.chat import (
    router,
    list_available_models,
    list_threads,
    create_thread,
    update_thread_title,
    delete_thread,
    get_thread_messages,
    stream_rag_chat,
    query_rag_chat,
    delete_chat_message,
)

__all__ = [
    "router",
    "list_available_models",
    "list_threads",
    "create_thread",
    "update_thread_title",
    "delete_thread",
    "get_thread_messages",
    "stream_rag_chat",
    "query_rag_chat",
    "delete_chat_message",
]
