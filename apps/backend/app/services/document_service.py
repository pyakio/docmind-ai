"""Document domain service encapsulating document lifecycle, leases, and vectorstore cleanup."""

import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, List
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.core.constants import (
    DOCUMENT_STATUS_DELETING,
    DOCUMENT_STATUS_FAILED,
    DOCUMENT_STATUS_PROCESSING,
)
from app.db.models import ChatMessage, Document
from app.rag.retrieval.retriever import document_retriever
from app.rag.vectorstore.chroma import vector_store_service
from app.core.logging import get_logger

logger = get_logger(__name__)

# Database-backed ingestion lease parameters
INGESTION_LEASE_DURATION = timedelta(minutes=5)
INGESTION_HEARTBEAT_INTERVAL_SECONDS = 30.0
STALE_PROCESSING_TIMEOUT = INGESTION_LEASE_DURATION


def utc_now_naive() -> datetime:
    """Return current UTC datetime without tzinfo (matches SQLite DateTime storage)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def normalize_utc_naive(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalize aware or naive datetime values to naive UTC for consistent comparisons."""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


class DocumentService:
    """Service handling document records, file storage pathing, leases, and two-phase cleanup."""

    @staticmethod
    def sanitize_filename(raw_filename: str, ext: str) -> str:
        """Generate a unique, sanitized storage filename preserving name and extension."""
        base_name = Path(raw_filename or "document.txt").name
        normalized_ext = (ext or "").strip().lower()
        clean_name = re.sub(r"[^\w\s.-]", "", base_name).strip()
        clean_name = re.sub(r"\s+", "_", clean_name)

        if normalized_ext and clean_name.lower().endswith(normalized_ext):
            stem = clean_name[: len(clean_name) - len(normalized_ext)]
        else:
            stem = clean_name

        stem = stem.strip("._- ")
        if not stem:
            stem = "upload"

        # Keep storage filename well within filesystem limits (255 bytes)
        max_stem_bytes = 120
        encoded_stem = stem.encode("utf-8")
        if len(encoded_stem) > max_stem_bytes:
            stem = encoded_stem[:max_stem_bytes].decode("utf-8", errors="ignore").rstrip("._- ") or "upload"

        return f"{int(time.time())}_{uuid.uuid4().hex}_{stem}{normalized_ext}"

    @staticmethod
    def generate_collection_name(user_id: int) -> str:
        """Generate a unique ChromaDB collection name scoped to user."""
        return f"user_{user_id}_doc_{int(time.time())}_{uuid.uuid4().hex[:6]}"

    @staticmethod
    def get_user_document(
        db: Session,
        document_id: int,
        user_id: int,
        include_deleting: bool = False,
    ) -> Optional[Document]:
        """Fetch a document strictly verifying ownership, hiding 'deleting' tombstones by default."""
        query = db.query(Document).filter(
            Document.id == document_id,
            Document.user_id == user_id,
        )
        if not include_deleting:
            query = query.filter(Document.status != DOCUMENT_STATUS_DELETING)
        return query.first()

    @staticmethod
    def list_user_documents(db: Session, user_id: int) -> List[Document]:
        """Retrieve all non-deleting documents belonging to a user ordered by newest first."""
        return (
            db.query(Document)
            .filter(
                Document.user_id == user_id,
                Document.status != DOCUMENT_STATUS_DELETING,
            )
            .order_by(Document.uploaded_at.desc())
            .all()
        )

    @staticmethod
    def list_user_deleting_documents(db: Session, user_id: int) -> List[Document]:
        """Retrieve owner-scoped 'deleting' tombstones so failed deletions remain retryable."""
        return (
            db.query(Document)
            .filter(
                Document.user_id == user_id,
                Document.status == DOCUMENT_STATUS_DELETING,
            )
            .order_by(Document.uploaded_at.desc())
            .all()
        )

    @staticmethod
    def create_document(
        db: Session,
        user_id: int,
        filename: str,
        file_type: str,
        file_size: int,
        file_path: str,
        vector_collection_name: str,
        status: str = DOCUMENT_STATUS_PROCESSING,
    ) -> Document:
        """Persist a new document record in the database.

        Rolls back only when the transaction fails before commit completes.
        If db.refresh() fails after commit, the committed record is preserved.
        """
        doc = Document(
            user_id=user_id,
            filename=filename,
            file_type=file_type,
            file_size=file_size,
            file_path=file_path,
            chunk_count=0,
            vector_collection_name=vector_collection_name,
            status=status,
        )
        try:
            db.add(doc)
            db.commit()
        except Exception:
            db.rollback()
            raise

        try:
            db.refresh(doc)
        except Exception as err:
            logger.error(
                f"[Documents] Failed to refresh committed document for collection='{vector_collection_name}': {err}"
            )
            raise
        return doc

    @staticmethod
    def is_file_referenced_in_db(
        db: Session,
        file_path: Optional[str],
        collection_name: Optional[str] = None,
    ) -> bool:
        """Return True if any committed Document record references file_path or collection_name."""
        conditions = []
        if file_path:
            conditions.append(Document.file_path == file_path)
            resolved_path = os.path.realpath(file_path)
            if resolved_path != file_path:
                conditions.append(Document.file_path == resolved_path)
        if collection_name:
            conditions.append(Document.vector_collection_name == collection_name)
        if not conditions:
            return False

        bind = db.get_bind() if hasattr(db, "get_bind") else None
        if bind is not None:
            with Session(bind=bind) as check_db:
                return (
                    check_db.query(Document.id)
                    .filter(or_(*conditions))
                    .first()
                    is not None
                )

        return (
            db.query(Document.id)
            .filter(or_(*conditions))
            .first()
            is not None
        )

    @classmethod
    def safe_cleanup_uploaded_file(
        cls,
        db: Session,
        file_path: Optional[str],
        collection_name: Optional[str] = None,
    ) -> bool:
        """Safely delete an uploaded file only when no committed record references it.

        Preserves the file if a reference exists, if the reference check fails,
        or if removal encounters an OSError. Missing files are ignored.
        """
        if not file_path:
            return False

        try:
            if cls.is_file_referenced_in_db(db, file_path, collection_name):
                logger.info(
                    f"[Documents] Preserving uploaded file '{file_path}' because a committed record references it or its collection."
                )
                return False
        except Exception as err:
            logger.warning(
                f"[Documents] Skipping cleanup of '{file_path}' because DB reference check failed: {err}"
            )
            return False

        try:
            os.remove(file_path)
            return True
        except FileNotFoundError:
            return False
        except OSError as err:
            logger.warning(f"[Documents] Could not remove uploaded file '{file_path}': {err}")
            return False

    @staticmethod
    def _stale_processing_cutoff() -> datetime:
        """Return naive UTC cutoff for legacy processing rows lacking lease_expires_at."""
        return utc_now_naive() - INGESTION_LEASE_DURATION

    @classmethod
    def is_actively_processing(cls, doc: Document, now: Optional[datetime] = None) -> bool:
        """Return True when a document holds an active, unexpired ingestion lease."""
        if doc.status != DOCUMENT_STATUS_PROCESSING:
            return False

        now_naive = normalize_utc_naive(now) or utc_now_naive()
        lease_exp = normalize_utc_naive(doc.lease_expires_at)
        if lease_exp is not None:
            return lease_exp > now_naive

        # Legacy fallback for rows without lease_expires_at yet
        uploaded_at = normalize_utc_naive(doc.uploaded_at)
        if uploaded_at is None:
            return True
        return uploaded_at > (now_naive - INGESTION_LEASE_DURATION)

    @classmethod
    def reconcile_expired_processing_for_user(cls, db: Session, user_id: int) -> int:
        """Transition expired-lease processing rows for a user to failed on read."""
        now = utc_now_naive()
        legacy_cutoff = now - INGESTION_LEASE_DURATION
        updated = (
            db.query(Document)
            .filter(
                Document.user_id == user_id,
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
        if updated:
            db.commit()
        return updated

    @classmethod
    def delete_document(cls, db: Session, doc: Document) -> bool:
        """Execute retryable two-phase deletion with a persistent 'deleting' tombstone.

        Phase 1: Atomically claim deletion (status='deleting', clear lease/job token) and commit
                 so no query, chat retrieval, or worker can treat the record as usable again.
        Phase 2: Idempotently remove ChromaDB collection, purge retrieval cache, and remove file.
                 Failures leave the record safely in 'deleting' for retry.
        Phase 3: Clear ChatMessage references and delete the Document row inside one transaction.
                 Finalization failures also preserve the 'deleting' tombstone for retry.

        Returns:
            True when deletion finishes, False if an active ingestion lease blocks deletion.
        """
        doc_id = doc.id
        user_id = doc.user_id
        collection_name = doc.vector_collection_name
        file_path = doc.file_path
        now = utc_now_naive()
        legacy_cutoff = now - INGESTION_LEASE_DURATION

        # Phase 1: Atomically transition to 'deleting' and commit before external cleanup
        claimed = (
            db.query(Document)
            .filter(
                Document.id == doc_id,
                Document.user_id == user_id,
                Document.vector_collection_name == collection_name,
                or_(
                    Document.status == DOCUMENT_STATUS_DELETING,
                    Document.status != DOCUMENT_STATUS_PROCESSING,
                    Document.lease_expires_at <= now,
                    and_(
                        Document.lease_expires_at.is_(None),
                        Document.uploaded_at <= legacy_cutoff,
                    ),
                ),
            )
            .update(
                {
                    Document.status: DOCUMENT_STATUS_DELETING,
                    Document.ingestion_job_token: None,
                    Document.lease_expires_at: None,
                },
                synchronize_session=False,
            )
        )
        if claimed == 0:
            db.rollback()
            return False
        db.commit()

        # Phase 2: Idempotent external artifact cleanup (never rolls back 'deleting')
        if not vector_store_service.delete_collection(collection_name):
            raise RuntimeError(
                f"Failed to delete vector collection '{collection_name}' for deleting document {doc_id}."
            )

        document_retriever.purge_cache(collection_name)

        if file_path:
            try:
                os.remove(file_path)
            except FileNotFoundError:
                pass
            except OSError as err:
                logger.warning(f"[Documents] Could not delete disk file '{file_path}': {err}")
                raise RuntimeError(
                    f"Failed to delete stored file for deleting document {doc_id}."
                ) from err

        # Phase 3: Finalize DB removal (failures preserve the committed 'deleting' tombstone)
        try:
            db.query(ChatMessage).filter(
                ChatMessage.document_id == doc_id,
            ).update({ChatMessage.document_id: None}, synchronize_session=False)

            db.query(Document).filter(
                Document.id == doc_id,
                Document.user_id == user_id,
                Document.vector_collection_name == collection_name,
                Document.status == DOCUMENT_STATUS_DELETING,
            ).delete(synchronize_session=False)

            db.commit()
        except Exception as err:
            db.rollback()
            logger.error(f"[Documents] Finalization failed for deleting doc_id={doc_id}: {err}")
            raise RuntimeError(f"Failed to finalize deletion for document {doc_id}.") from err

        return True


document_service = DocumentService()
