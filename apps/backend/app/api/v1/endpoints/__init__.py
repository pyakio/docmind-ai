"""V1 API endpoint routers."""

from app.api.v1.endpoints.auth import router as auth_router
from app.api.v1.endpoints.chat import router as chat_router
from app.api.v1.endpoints.documents import router as documents_router
from app.api.v1.endpoints.health import router as health_router

__all__ = [
    "auth_router",
    "chat_router",
    "documents_router",
    "health_router",
]
