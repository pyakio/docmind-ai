"""V1 API router aggregating all domain endpoints."""

from fastapi import APIRouter
from app.api.v1.endpoints import (
    health_router,
    auth_router,
    documents_router,
    chat_router,
)

api_router = APIRouter()

api_router.include_router(health_router)
api_router.include_router(auth_router)
api_router.include_router(documents_router)
api_router.include_router(chat_router)

__all__ = ["api_router"]
