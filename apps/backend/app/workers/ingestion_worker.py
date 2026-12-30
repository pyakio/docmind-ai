"""Background document ingestion worker with DB-backed leases, heartbeats, and job tokens."""

import threading
import time
import uuid
from typing import Optional
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.core.constants import (
    DOCUMENT_STATUS_DELETING,
    DOCUMENT_STATUS_FAILED,
    DOCUMENT_STATUS_PROCESSING,
    DOCUMENT_STATUS_READY,
)
from app.db.database import SessionLocal
from app.db.models import Document
from app.rag.chunking.chunker import chunker_service
from app.rag.pipeline.engine import rag_engine
from app.rag.retrieval.retriever import document_retriever
from app.rag.vectorstore.chroma import vector_store_service
from app.services.document_service import (
    INGESTION_HEARTBEAT_INTERVAL_SECONDS,
    INGESTION_LEASE_DURATION,
    document_service,
    utc_now_naive,
)
from app.core.logging import get_logger

logger = get_logger(__name__)


def _claim_ingestion_lease(
    db: Session,
    doc_id: int,
    user_id: int,
    collection_name: str,
    job_token: str,
) -> bool:
    """Atomically acquire an ingestion lease for a fresh or expired processing document."""
    now = utc_now_naive()
    lease_expires_at = now + INGESTION_LEASE_DURATION
    claimed = (
        db.query(Document)
        .filter(
            Document.id == doc_id,
            Document.user_id == user_id,
            Document.vector_collection_name == collection_name,
            Document.status == DOCUMENT_STATUS_PROCESSING,
            or_(
                Document.lease_expires_at.is_(None),
                Document.lease_expires_at <= now,
            ),
        )
        .update(
            {
                Document.ingestion_job_token: job_token,
                Document.lease_expires_at: lease_expires_at,
                Document.error_message: None,
            },
            synchronize_session=False,
        )
    )
    if claimed == 0:
        db.rollback()
        return False
    db.commit()
    return True


def _renew_ingestion_lease_status(
    doc_id: int,
    user_id: int,
    collection_name: str,
    job_token: str,
) -> str:
    """Renew an active lease using a short-lived independent DB session.

    Returns:
        'renewed' when the active lease was extended,
        'lost' when the row no longer matches this job token / status,
        'error' when a transient database error prevented renewal.
    """
    hb_db: Session = SessionLocal()
    try:
        new_expiry = utc_now_naive() + INGESTION_LEASE_DURATION
        updated = (
            hb_db.query(Document)
            .filter(
                Document.id == doc_id,
                Document.user_id == user_id,
                Document.vector_collection_name == collection_name,
                Document.ingestion_job_token == job_token,
                Document.status == DOCUMENT_STATUS_PROCESSING,
            )
            .update(
                {Document.lease_expires_at: new_expiry},
                synchronize_session=False,
            )
        )
        hb_db.commit()
        return "renewed" if updated == 1 else "lost"
    except Exception as err:
        hb_db.rollback()
        logger.warning(f"[IngestionWorker] Heartbeat renewal failed for doc_id={doc_id}: {err}")
        return "error"
    finally:
        hb_db.close()


def renew_ingestion_lease(
    doc_id: int,
    user_id: int,
    collection_name: str,
    job_token: str,
) -> bool:
    """Extend an active ingestion lease using a short-lived independent DB session."""
    return _renew_ingestion_lease_status(doc_id, user_id, collection_name, job_token) == "renewed"


class _LeaseHeartbeat:
    """Periodic daemon thread renewing an active ingestion lease until exit."""

    def __init__(
        self,
        doc_id: int,
        user_id: int,
        collection_name: str,
        job_token: str,
        interval_seconds: float = INGESTION_HEARTBEAT_INTERVAL_SECONDS,
        max_transient_errors: int = 3,
        retry_delay_seconds: float = 0.5,
    ):
        self.doc_id = doc_id
        self.user_id = user_id
        self.collection_name = collection_name
        self.job_token = job_token
        self.interval_seconds = interval_seconds
        self.max_transient_errors = max(1, int(max_transient_errors))
        self.retry_delay_seconds = max(0.0, float(retry_delay_seconds))
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.lost = False

    def __enter__(self) -> "_LeaseHeartbeat":
        self._thread = threading.Thread(
            target=self._run,
            name=f"ingest-hb-{self.doc_id}",
            daemon=True,
        )
        self._thread.start()
        return self

    def _run(self) -> None:
        consecutive_errors = 0
        while not self._stop_event.wait(self.interval_seconds):
            status = _renew_ingestion_lease_status(
                self.doc_id,
                self.user_id,
                self.collection_name,
                self.job_token,
            )
            if status == "renewed":
                consecutive_errors = 0
                continue
            if status == "lost":
                self.lost = True
                return

            # Transient DB failure: retry briefly before giving up on the lease
            consecutive_errors += 1
            if consecutive_errors >= self.max_transient_errors:
                self.lost = True
                return
            if self._stop_event.wait(self.retry_delay_seconds):
                return

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


def _owns_active_lease(
    db: Session,
    doc_id: int,
    user_id: int,
    collection_name: str,
    job_token: str,
) -> bool:
    """Check whether this exact worker job token still owns a processing document.

    Ends the read transaction immediately after checking so pooled connections are
    not held open across slow vector indexing or summary generation.
    """
    db.expire_all()
    try:
        return (
            db.query(Document.id)
            .filter(
                Document.id == doc_id,
                Document.user_id == user_id,
                Document.vector_collection_name == collection_name,
                Document.ingestion_job_token == job_token,
                Document.status == DOCUMENT_STATUS_PROCESSING,
            )
            .first()
            is not None
        )
    finally:
        db.rollback()


def _should_cleanup_collection(
    db: Session,
    doc_id: int,
    user_id: int,
    collection_name: str,
    job_token: str,
) -> bool:
    """Return True only when no other active/completed attempt owns this collection_name."""
    db.expire_all()
    row = (
        db.query(Document.user_id, Document.vector_collection_name, Document.status, Document.ingestion_job_token)
        .filter(Document.id == doc_id)
        .first()
    )
    if row is None:
        return True
    row_user_id, row_col, row_status, row_token = row
    if row_user_id != user_id or row_col != collection_name:
        return True
    if row_status == DOCUMENT_STATUS_DELETING:
        return True
    # Another attempt (different job token) or a finished ready doc owns this collection
    if row_status == DOCUMENT_STATUS_READY:
        return False
    if row_token is not None and row_token != job_token:
        return False
    return True


def _cleanup_obsolete_collection(collection_name: str) -> bool:
    """Remove only this worker's own obsolete collection and its retrieval cache entries."""
    deleted = vector_store_service.delete_collection(collection_name)
    document_retriever.purge_cache(collection_name)
    if not deleted:
        logger.warning(
            f"[IngestionWorker] Deferred cleanup failed for obsolete collection '{collection_name}'; "
            "it remains tracked for retry during reconciliation."
        )
    return deleted


def reconcile_stale_processing_documents() -> int:
    """Mark expired-lease 'processing' rows as failed and retry abandoned 'deleting' rows."""
    db: Session = SessionLocal()
    try:
        now = utc_now_naive()
        legacy_cutoff = now - INGESTION_LEASE_DURATION

        reconciled_processing = (
            db.query(Document)
            .filter(
                Document.status == DOCUMENT_STATUS_PROCESSING,
                or_(
                    Document.lease_expires_at <= now,
                    and_(
                        Document.lease_expires_at.is_(None),
                        Document.uploaded_at <= legacy_cutoff,
                    ),
                ),
            )
            .update(
                {
                    Document.status: DOCUMENT_STATUS_FAILED,
                    Document.ingestion_job_token: None,
                    Document.lease_expires_at: None,
                    Document.error_message: "Ingestion lease expired before completion. Please delete and re-upload.",
                },
                synchronize_session=False,
            )
        )
        db.commit()

        # Retry any abandoned 'deleting' tombstones left behind by crashes/transient errors
        deleting_docs = (
            db.query(Document)
            .filter(Document.status == DOCUMENT_STATUS_DELETING)
            .all()
        )
        reconciled_deleting = 0
        for d in deleting_docs:
            doc_id = d.id
            try:
                if document_service.delete_document(db, d):
                    reconciled_deleting += 1
            except Exception as del_err:
                db.rollback()
                logger.warning(f"[IngestionWorker] Retry cleanup failed for deleting doc_id={doc_id}: {del_err}")

        # Retry any pending vector deletions left behind by failed worker cleanups,
        # skipping collections owned by active/ready documents.
        for pending_col in vector_store_service.list_pending_deletes():
            active_owner = (
                db.query(Document.id)
                .filter(
                    Document.vector_collection_name == pending_col,
                    Document.status != DOCUMENT_STATUS_FAILED,
                )
                .first()
            )
            if active_owner is not None:
                continue
            try:
                if _cleanup_obsolete_collection(pending_col):
                    reconciled_deleting += 1
            except Exception as pending_err:
                logger.warning(
                    f"[IngestionWorker] Pending vector cleanup retry failed for '{pending_col}': {pending_err}"
                )

        if reconciled_processing or reconciled_deleting:
            logger.warning(
                f"[IngestionWorker] Startup recovery reconciled {reconciled_processing} expired "
                f"processing document(s) and completed {reconciled_deleting} abandoned deletion(s)."
            )
        return reconciled_processing + reconciled_deleting
    except Exception as err:
        db.rollback()
        logger.error(f"[IngestionWorker] Failed to reconcile stale documents: {err}")
        return 0
    finally:
        db.close()


def ingest_document_task(
    doc_id: int,
    file_path: str,
    user_id: int,
    collection_name: str,
    filename: str,
    ext: str,
    file_size: int,
    job_token: Optional[str] = None,
):
    """Background worker task using a unique job token and renewable DB-backed lease."""
    db: Session = SessionLocal()
    start_time = time.time()
    token = job_token or uuid.uuid4().hex
    indexing_attempted = False
    lease_claimed = False
    try:
        logger.info(f"[IngestionWorker] Ingesting doc_id={doc_id} ('{filename}')...")

        # 0. Atomically claim ingestion lease
        if not _claim_ingestion_lease(db, doc_id, user_id, collection_name, token):
            logger.info(
                f"[IngestionWorker] Skipping ingestion: could not claim lease for doc_id={doc_id} "
                f"(user_id={user_id}, collection='{collection_name}')."
            )
            return
        lease_claimed = True

        with _LeaseHeartbeat(doc_id, user_id, collection_name, token) as hb:
            # 1. Extract text and create semantic chunks
            extracted_text = chunker_service.extract_text(file_path)
            if not extracted_text or not extracted_text.strip():
                raise ValueError(f"Could not extract readable text from '{filename}'.")

            chunks = chunker_service.create_chunks(extracted_text, source_filename=filename)
            if not chunks:
                raise ValueError(f"No valid text chunks generated from '{filename}'.")

            total_pages = max(1, extracted_text.count("--- [Page "))

            # Verify lease ownership before writing vectors
            if hb.lost or not _owns_active_lease(db, doc_id, user_id, collection_name, token):
                raise RuntimeError("Ingestion aborted because the active lease could not be confirmed.")

            # 2. Embed & Index chunks in ChromaDB (mark attempt before call so partial writes clean up)
            indexing_attempted = True
            indexed_count = vector_store_service.add_document_chunks(
                collection_name=collection_name,
                chunks=chunks,
                document_id=doc_id
            )
            if not indexed_count or indexed_count <= 0:
                raise RuntimeError(f"Failed to index document chunks for '{filename}'.")

            # Verify lease ownership before slow summary LLM call
            if hb.lost or not _owns_active_lease(db, doc_id, user_id, collection_name, token):
                raise RuntimeError("Ingestion aborted because the active lease could not be confirmed.")

            # 3. Generate Auto Summary
            summary_result = rag_engine.generate_auto_summary(
                collection_name=collection_name,
                filename=filename,
                file_size_bytes=file_size,
                doc_type=ext,
                total_pages=total_pages
            )
            summary_text = summary_result.get("summary", "")

            # 4. Atomically finalize only if ID, owner, collection, job token, and status still match
            updated_rows = (
                db.query(Document)
                .filter(
                    Document.id == doc_id,
                    Document.user_id == user_id,
                    Document.vector_collection_name == collection_name,
                    Document.ingestion_job_token == token,
                    Document.status == DOCUMENT_STATUS_PROCESSING,
                )
                .update(
                    {
                        Document.chunk_count: indexed_count,
                        Document.status: DOCUMENT_STATUS_READY,
                        Document.summary: summary_text,
                        Document.error_message: None,
                        Document.ingestion_job_token: None,
                        Document.lease_expires_at: None,
                    },
                    synchronize_session=False,
                )
            )
            db.commit()

            if updated_rows == 0:
                logger.info(
                    f"[IngestionWorker] Job token no longer owns doc_id={doc_id}; skipping publish."
                )
                if _should_cleanup_collection(db, doc_id, user_id, collection_name, token):
                    _cleanup_obsolete_collection(collection_name)
                return

        elapsed_ms = round((time.time() - start_time) * 1000, 2)
        logger.info(
            f"[IngestionWorker] Successfully ingested doc_id={doc_id} for user_id={user_id} "
            f"in {elapsed_ms}ms with {indexed_count} indexed chunks."
        )

    except Exception as e:
        logger.error(f"[IngestionWorker] Ingestion failed for doc_id={doc_id}: {e}", exc_info=True)
        try:
            db.rollback()
            if lease_claimed:
                failed_rows = (
                    db.query(Document)
                    .filter(
                        Document.id == doc_id,
                        Document.user_id == user_id,
                        Document.vector_collection_name == collection_name,
                        Document.ingestion_job_token == token,
                        Document.status == DOCUMENT_STATUS_PROCESSING,
                    )
                    .update(
                        {
                            Document.status: DOCUMENT_STATUS_FAILED,
                            Document.error_message: str(e)[:200],
                            Document.ingestion_job_token: None,
                            Document.lease_expires_at: None,
                        },
                        synchronize_session=False,
                    )
                )
                db.commit()
                if indexing_attempted:
                    if failed_rows > 0:
                        _cleanup_obsolete_collection(collection_name)
                    elif _should_cleanup_collection(db, doc_id, user_id, collection_name, token):
                        _cleanup_obsolete_collection(collection_name)
        except Exception as rollback_err:
            logger.error(f"[IngestionWorker] Failed to record failure state for doc_id={doc_id}: {rollback_err}")
    finally:
        db.close()
