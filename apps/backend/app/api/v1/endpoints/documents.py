"""Document upload, status, auto-summary, listing, and deletion endpoints."""

import asyncio
import os
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, BackgroundTasks, status
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.api.deps import get_db, get_current_user
from app.db.models import Document, User
from app.db.session import SessionLocal
from app.services.document_service import document_service
from app.workers.ingestion_worker import ingest_document_task
from app.rag.pipeline.engine import rag_engine
from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/documents", tags=["Documents & Vectors"])

UPLOAD_DIR = settings.UPLOAD_DIR
os.makedirs(UPLOAD_DIR, exist_ok=True)


@router.post("/upload", status_code=status.HTTP_201_CREATED)
async def upload_document(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Upload document/image, enforce size/type limits, and start asynchronous ChromaDB indexing."""
    raw_filename = Path(file.filename or "document.txt").name
    ext = os.path.splitext(raw_filename)[1].lower()

    if ext not in settings.ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported file type '{ext}'. Allowed: {', '.join(settings.ALLOWED_EXTENSIONS)}"
        )

    user_upload_dir = os.path.join(UPLOAD_DIR, f"user_{current_user.id}")
    os.makedirs(user_upload_dir, exist_ok=True)
    resolved_user_dir = Path(user_upload_dir).resolve()

    # Allocate a unique file path with exclusive creation ("xb") to prevent collisions/overwrites
    max_attempts = 5
    buffer = None
    file_path = None
    for _ in range(max_attempts):
        candidate_name = document_service.sanitize_filename(raw_filename, ext)
        candidate_path = os.path.join(user_upload_dir, candidate_name)
        if Path(candidate_path).resolve().parent != resolved_user_dir:
            logger.error(f"[Upload] Rejected resolved upload path outside user directory for user_id={current_user.id}")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid upload filename."
            )
        try:
            buffer = open(candidate_path, "xb")
            file_path = candidate_path
            break
        except FileExistsError:
            continue
        except OSError as e:
            logger.error(f"[Upload] Failed to create upload file for user_id={current_user.id}: {e}", exc_info=True)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to save uploaded file on server."
            )

    if buffer is None or file_path is None:
        logger.error(f"[Upload] Exhausted unique filename retries for user_id={current_user.id}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to allocate a unique filename for upload."
        )

    # Stream file to disk while enforcing max file size
    chunk_size = 1024 * 1024  # 1MB chunks
    file_size = 0
    try:
        with buffer:
            while chunk := await file.read(chunk_size):
                file_size += len(chunk)
                if file_size > settings.MAX_UPLOAD_SIZE_BYTES:
                    max_mb = settings.MAX_UPLOAD_SIZE_BYTES // (1024 * 1024)
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail=f"File exceeds maximum allowed upload size of {max_mb} MB."
                    )
                buffer.write(chunk)
    except HTTPException:
        db.rollback()
        document_service.safe_cleanup_uploaded_file(db, file_path)
        raise
    except asyncio.CancelledError:
        db.rollback()
        document_service.safe_cleanup_uploaded_file(db, file_path)
        raise
    except Exception as e:
        db.rollback()
        document_service.safe_cleanup_uploaded_file(db, file_path)
        logger.error(f"[Upload] File write error for user_id={current_user.id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to save uploaded file on server."
        )

    user_id = current_user.id
    uploaded_filename = file.filename
    collection_name = document_service.generate_collection_name(user_id)

    # Save initial Document record in DB with 'processing' status
    try:
        doc = document_service.create_document(
            db=db,
            user_id=user_id,
            filename=uploaded_filename,
            file_type=ext,
            file_size=file_size,
            file_path=file_path,
            vector_collection_name=collection_name,
            status="processing",
        )
    except HTTPException:
        db.rollback()
        document_service.safe_cleanup_uploaded_file(db, file_path, collection_name)
        raise
    except Exception as e:
        db.rollback()
        document_service.safe_cleanup_uploaded_file(db, file_path, collection_name)
        logger.error(
            f"[Upload] Document creation failed for user_id={user_id}: {e}",
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to register uploaded document."
        )

    # Copy primitive response/task values and release the request-scoped DB connection
    # before scheduling background ingestion. On FastAPI >= 0.118.0, request-scoped
    # dependency teardown (including get_current_user's cached get_db) runs AFTER
    # background tasks finish; closing here returns the pooled connection immediately
    # and stays compatible with FastAPI >= 0.110.0 (no scope="function" requirement).
    doc_id = doc.id
    doc_filename = doc.filename
    doc_file_size = doc.file_size
    doc_status = doc.status
    doc_collection = doc.vector_collection_name
    doc_uploaded_at = doc.uploaded_at
    db.close()

    # Launch background task for extraction, chunking, and embedding
    background_tasks.add_task(
        ingest_document_task,
        doc_id=doc_id,
        file_path=file_path,
        user_id=user_id,
        collection_name=collection_name,
        filename=uploaded_filename,
        ext=ext,
        file_size=file_size
    )

    return {
        "message": "Document uploaded and processing started.",
        "document": {
            "id": doc_id,
            "filename": doc_filename,
            "file_size": doc_file_size,
            "status": doc_status,
            "vector_collection": doc_collection,
            "uploaded_at": doc_uploaded_at
        }
    }


@router.get("/status/{document_id}")
def get_document_status(
    document_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Poll ingestion status and get auto-summary when ready."""
    document_service.reconcile_expired_processing_for_user(db, current_user.id)
    doc = document_service.get_user_document(db, document_id, current_user.id)
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")

    return {
        "id": doc.id,
        "filename": doc.filename,
        "status": doc.status,
        "chunk_count": doc.chunk_count,
        "summary": doc.summary,
        "error_message": doc.error_message,
        "uploaded_at": doc.uploaded_at
    }


@router.get("/auto-summary/{document_id}")
def get_auto_summary(
    document_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Fetch auto-generated structured summary for a ready document."""
    doc = document_service.get_user_document(
        db, document_id, current_user.id, include_deleting=True
    )
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")

    if doc.status == "processing":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Document is still processing and its summary is not ready yet."
        )
    if doc.status == "deleting":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Document is being deleted and its summary is unavailable."
        )
    if doc.status != "ready":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Document ingestion failed; summary is unavailable."
        )

    if doc.summary:
        return {
            "document_name": doc.filename,
            "summary": doc.summary,
            "status": doc.status
        }

    # Copy all required primitive values and release the request-scoped DB session
    # before invoking the potentially slow summary generation model call.
    doc_id = doc.id
    user_id = current_user.id
    collection_name = doc.vector_collection_name
    filename = doc.filename
    file_size = doc.file_size
    file_type = doc.file_type
    db.close()

    summary_result = rag_engine.generate_auto_summary(
        collection_name=collection_name,
        filename=filename,
        file_size_bytes=file_size,
        doc_type=file_type
    )

    generated_summary = (
        summary_result.get("summary", "").strip()
        if isinstance(summary_result, dict) and isinstance(summary_result.get("summary"), str)
        else ""
    )
    fallback_summary = f"{filename} has been indexed and is ready for questions."

    save_db: Session = SessionLocal()
    try:
        current_row = (
            save_db.query(Document.status, Document.vector_collection_name)
            .filter(Document.id == doc_id, Document.user_id == user_id)
            .first()
        )
        if current_row is None:
            raise HTTPException(status_code=404, detail="Document not found.")
        row_status, row_collection = current_row
        if row_collection != collection_name:
            raise HTTPException(status_code=404, detail="Document not found.")
        if row_status == "deleting":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Document is being deleted and its summary is unavailable."
            )
        if row_status != "ready":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Document ingestion failed; summary is unavailable."
            )

        if generated_summary and generated_summary != fallback_summary:
            save_db.query(Document).filter(
                Document.id == doc_id,
                Document.user_id == user_id,
                Document.vector_collection_name == collection_name,
                Document.status == "ready",
                or_(Document.summary.is_(None), Document.summary == ""),
            ).update({Document.summary: generated_summary}, synchronize_session=False)
            save_db.commit()
    except Exception:
        save_db.rollback()
        raise
    finally:
        save_db.close()

    return summary_result


@router.get("")
def list_documents(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """List all uploaded documents for the current user."""
    document_service.reconcile_expired_processing_for_user(db, current_user.id)
    docs = document_service.list_user_documents(db, current_user.id)
    return [
        {
            "id": d.id,
            "filename": d.filename,
            "file_type": d.file_type,
            "file_size": d.file_size,
            "chunk_count": d.chunk_count,
            "status": d.status,
            "summary": d.summary,
            "vector_collection_name": d.vector_collection_name,
            "uploaded_at": d.uploaded_at
        }
        for d in docs
    ]


@router.get("/pending-deletions")
def list_pending_deletions(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """List the current user's incomplete 'deleting' tombstones so deletion can be retried after reload.

    Tombstones remain excluded from GET /documents and unavailable to chat/RAG retrieval.
    """
    docs = document_service.list_user_deleting_documents(db, current_user.id)
    return [
        {
            "id": d.id,
            "filename": d.filename,
            "file_type": d.file_type,
            "file_size": d.file_size,
            "status": d.status,
            "vector_collection_name": d.vector_collection_name,
            "uploaded_at": d.uploaded_at
        }
        for d in docs
    ]


@router.delete("/{document_id}")
def delete_document(
    document_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Delete a document via retryable two-phase deletion (blocks active ingestion leases)."""
    doc = document_service.get_user_document(
        db, document_id, current_user.id, include_deleting=True
    )
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")

    if document_service.is_actively_processing(doc):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Document is currently processing and cannot be deleted yet."
        )

    filename = doc.filename
    try:
        deleted = document_service.delete_document(db, doc)
    except RuntimeError as err:
        logger.error(f"[Documents] Delete failed for doc_id={document_id}: {err}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Deletion is in progress and artifacts could not be fully removed. Please retry."
        )

    if not deleted:
        still_exists = document_service.get_user_document(
            db, document_id, current_user.id, include_deleting=True
        )
        if still_exists:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Document is currently processing and cannot be deleted yet."
            )
        raise HTTPException(status_code=404, detail="Document not found.")

    return {"message": f"Document '{filename}' and vectors deleted successfully."}
