import os
import sys
from pathlib import Path

# Add apps/backend to sys.path
BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import setup_isolated_test_env

setup_isolated_test_env()

def test_imports():
    """Verify clean importability of all backend architecture packages and modular layers."""
    # Core Layer
    from app.core.config import settings
    from app.core.security import verify_password, get_password_hash
    from app.core.constants import DOCUMENT_STATUS_READY, PROVIDER_ANTHROPIC
    from app.core.exceptions import DocMindException, DocumentNotFoundError

    # DB Layer
    from app.db.base import Base, utc_now
    from app.db.session import engine, SessionLocal, init_db, get_db
    from app.db.database import Base as CompatBase
    from app.db.models import User, Document, ConversationThread, ChatMessage

    # Schemas Layer
    from app.schemas.auth import UserRegisterSchema, UserLoginSchema
    from app.schemas.chat import ChatQueryRequest
    from app.schemas.document import DocumentMeta, DocumentUploadResponse
    from app.schemas.documents import DocumentListItem as CompatDocListItem

    # Services Layer
    from app.services.auth_service import auth_service
    from app.services.document_service import document_service
    from app.services.chat_service import chat_service

    # API Layer & Dependencies
    from app.api.deps import get_db as dep_get_db, get_current_user
    from app.api.v1.endpoints import auth_router, chat_router, documents_router, health_router
    from app.api.v1.router import api_router

    # Background Workers
    from app.workers.ingestion_worker import ingest_document_task

    # RAG Layer
    from app.rag.parsing.parser import document_parser
    from app.rag.chunking.chunker import chunker_service
    from app.rag.embeddings.service import embedding_service
    from app.rag.vectorstore.chroma import vector_store_service
    from app.rag.retrieval.retriever import document_retriever
    from app.rag.query.analyzer import query_understanding_engine
    from app.rag.prompts.builder import prompt_builder_service
    from app.rag.generation.router import llm_router_service
    from app.rag.pipeline.engine import rag_engine

    # App Entrypoint
    from app.main import app

    assert app is not None
    assert settings.PROJECT_NAME == "DocMind AI Backend"
    assert Base is CompatBase
    assert auth_service is not None
    assert document_service is not None
    assert chat_service is not None
    print("✓ All core backend, modular services, RAG, and API modules imported successfully without errors.")

if __name__ == "__main__":
    test_imports()
