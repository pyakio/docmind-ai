from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import (
    settings,
    validate_email_configuration,
    validate_secret_key_configuration,
    validate_trusted_proxy_configuration,
)
from app.core.middleware import UploadBodySizeLimitMiddleware
from app.db.session import init_db
from app.api.v1.router import api_router
from app.core.logging import logger

def run_startup_checks_and_init(settings_obj=settings, init_db_fn=init_db) -> None:
    """Validate security & email configuration before running DB migrations.

    Ensuring email recovery validation runs before init_db() prevents the Wave 2
    password_reset_required migration from locking out existing accounts when no
    working recovery channel is configured.
    """
    validate_secret_key_configuration(settings_obj)
    validate_trusted_proxy_configuration(settings_obj)
    validate_email_configuration(settings_obj)

    if init_db_fn is init_db:
        init_db_fn(settings_obj=settings_obj)
    else:
        init_db_fn()
    logger.info("[Main] Database initialized and verified.")


run_startup_checks_and_init(settings, init_db)

# Reconcile abandoned 'processing' documents left over from prior crashes/restarts
from app.workers.ingestion_worker import reconcile_stale_processing_documents
reconcile_stale_processing_documents()

app = FastAPI(
    title=settings.PROJECT_NAME,
    description="Python FastAPI backend for DocMind AI featuring password security, ChromaDB vector database, LangChain chunking, OpenAI embeddings, and Multi-LLM RAG support (Claude, ChatGPT, Gemini).",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc"
)

# Pre-multipart streaming body size limiter (runs before route dependencies & form parsing)
app.add_middleware(UploadBodySizeLimitMiddleware)

# CORS Middleware Setup (outermost so 413 responses also carry CORS headers)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include API Routers
app.include_router(api_router, prefix=settings.API_V1_STR)

@app.get("/")
def root():
    return {
        "message": "Welcome to DocMind AI Backend API",
        "docs": "/docs",
        "health": f"{settings.API_V1_STR}/health"
    }

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
