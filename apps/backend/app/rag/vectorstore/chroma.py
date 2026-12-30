import contextlib
try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None
try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX fallback
    msvcrt = None
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import List, Dict, Any, Optional, Set, Tuple
import chromadb
from chromadb import errors as chromadb_errors
from chromadb.config import Settings as ChromaSettings
from app.core.config import settings
from app.rag.embeddings.service import embedding_service
from app.core.logging import get_logger

logger = get_logger(__name__)

PENDING_DELETES_FILENAME = ".pending_vector_deletes.json"

# Version-compatible ChromaDB exception classes (0.4.x / 0.5.x / 1.x)
_MISSING_COLLECTION_EXC_TYPES = tuple(
    exc_type
    for exc_type in (
        ValueError,
        getattr(chromadb_errors, "NotFoundError", None),
        getattr(chromadb_errors, "InvalidCollectionException", None),
    )
    if isinstance(exc_type, type)
)


def _is_exact_collection_not_found(err: Exception, collection_name: str) -> bool:
    """Return True only for genuine ChromaDB collection-does-not-exist errors.

    Handles ChromaDB 0.4.x (ValueError), 0.5.x (InvalidCollectionException),
    1.0.0 ('does not exists'), and 1.x (NotFoundError) without treating unrelated
    missing-file/segment errors as successful deletions.
    """
    if not isinstance(err, _MISSING_COLLECTION_EXC_TYPES):
        return False
    msg = str(err or "").strip()
    pattern = rf"collection\s+\[?{re.escape(collection_name)}\]?\s+does not exists?\.?"
    return bool(re.fullmatch(pattern, msg, re.IGNORECASE))


def _is_valid_uuid(value: str) -> bool:
    try:
        parsed = uuid.UUID(str(value))
        return str(parsed) == str(value).lower()
    except (ValueError, TypeError, AttributeError):
        return False


def _extract_queue_topic_collection_id(topic: str) -> Optional[str]:
    """Return the validated collection UUID suffix of a Chroma persistent queue topic."""
    if not isinstance(topic, str) or not topic.startswith("persistent://"):
        return None
    parts = topic.split("/")
    if len(parts) < 5 or not parts[-1]:
        return None
    col_id = parts[-1]
    return col_id if _is_valid_uuid(col_id) else None


def _is_valid_pending_token(value: str) -> bool:
    """Accept either a segment UUID or a validated Chroma persistent queue topic."""
    return _is_valid_uuid(value) or _extract_queue_topic_collection_id(value) is not None

def _fsync_parent_dir(parent_dir: Path) -> None:
    """Persist a directory entry update (e.g. after os.replace) on POSIX platforms.

    Native Windows rejects os.open() on directories with PermissionError/EACCES.
    """
    if os.name == "nt" or not hasattr(os, "O_RDONLY"):
        return
    dir_fd = None
    try:
        dir_fd = os.open(str(parent_dir), os.O_RDONLY)
        os.fsync(dir_fd)
    finally:
        if dir_fd is not None:
            os.close(dir_fd)


_PROCESS_REGISTRY_LOCKS_GUARD = threading.Lock()
_PROCESS_REGISTRY_LOCKS: Dict[str, threading.Lock] = {}
_WINDOWS_LOCK_TIMEOUT_SECONDS = 30.0
_WINDOWS_LOCK_RETRY_SECONDS = 0.02


def _get_process_registry_lock(lock_path: Path) -> threading.Lock:
    """Return a process-wide threading.Lock keyed by the canonical lock-file path."""
    key = os.path.abspath(str(lock_path.resolve()))
    with _PROCESS_REGISTRY_LOCKS_GUARD:
        lock = _PROCESS_REGISTRY_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PROCESS_REGISTRY_LOCKS[key] = lock
        return lock


def _acquire_interprocess_lock(lock_file, lock_timeout_seconds: float = _WINDOWS_LOCK_TIMEOUT_SECONDS) -> str:
    """Acquire an exclusive OS interprocess lock on lock_file (POSIX fcntl or Windows msvcrt).

    Fails closed if neither backend is available instead of silently falling back to
    an in-process threading.Lock alone.
    """
    fd = lock_file.fileno()
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return "fcntl"

    if msvcrt is not None:
        # Ensure at least 1 byte exists at offset 0 so byte-range locking is consistent
        # across all processes opening the same lock file on native Windows.
        lock_file.seek(0, os.SEEK_END)
        if lock_file.tell() == 0:
            lock_file.write(b"\0")
            lock_file.flush()

        deadline = time.monotonic() + max(0.1, float(lock_timeout_seconds))
        while True:
            lock_file.seek(0)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return "msvcrt"
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        "Timed out acquiring Windows interprocess registry lock."
                    ) from None
                time.sleep(_WINDOWS_LOCK_RETRY_SECONDS)

    raise RuntimeError(
        "No interprocess file-locking backend available (expected fcntl or msvcrt)."
    )


def _release_interprocess_lock(lock_file, backend: str) -> None:
    """Release an OS interprocess lock acquired by _acquire_interprocess_lock."""
    fd = lock_file.fileno()
    if backend == "fcntl" and fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
    elif backend == "msvcrt" and msvcrt is not None:
        lock_file.seek(0)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


class ChromaVectorStore:
    """Production-grade Vector Storage & Database Operations for DocMind AI.
    
    Responsible exclusively for ChromaDB client lifecycle, collection management,
    vector persistence, and raw database queries. Higher-level retrieval strategies,
    diversity filtering, and caching are managed by the retrieval layer.
    """

    def __init__(self):
        self.persist_dir = os.path.abspath(settings.CHROMADB_DIR)
        self._cleanup_lock = threading.Lock()
        try:
            os.makedirs(self.persist_dir, exist_ok=True)
            self.client = chromadb.PersistentClient(
                path=self.persist_dir,
                settings=ChromaSettings(allow_reset=True, anonymized_telemetry=False)
            )
            logger.info("[VectorStore] Persistent ChromaDB client initialized successfully.")
        except Exception as e:
            logger.error(f"[VectorStore] Failed to initialize ChromaDB client: {e}", exc_info=True)
            self.client = None

    def _pending_deletes_path(self) -> Path:
        return Path(self.persist_dir) / PENDING_DELETES_FILENAME

    def _pending_deletes_lock_path(self) -> Path:
        return Path(self.persist_dir) / ".pending_vector_deletes.lock"

    @contextlib.contextmanager
    def _registry_lock(self):
        """Serialize pending-delete registry operations across threads and processes."""
        lock_path = self._pending_deletes_lock_path()
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        process_lock = _get_process_registry_lock(lock_path)
        with self._cleanup_lock, process_lock:
            with open(lock_path, "a+b") as lock_file:
                backend = _acquire_interprocess_lock(lock_file)
                try:
                    yield
                finally:
                    _release_interprocess_lock(lock_file, backend)

    def _load_pending_deletes(self) -> Optional[Dict[str, List[str]]]:
        """Load pending vector deletions registry.

        Returns {} only when the registry file does not exist yet.
        Returns None when the file exists but cannot be read or parsed, so callers
        fail closed instead of overwriting existing pending entries.
        """
        path = self._pending_deletes_path()
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                logger.warning("[VectorStore] Pending delete registry is not a JSON object; failing closed.")
                return None
            parsed: Dict[str, List[str]] = {}
            for k, v in data.items():
                if not isinstance(v, list):
                    logger.warning(
                        f"[VectorStore] Pending delete registry entry for '{k}' is invalid; failing closed."
                    )
                    return None
                parsed[str(k)] = [str(s) for s in v if _is_valid_pending_token(str(s))]
            return parsed
        except Exception as err:
            logger.warning(f"[VectorStore] Could not read pending delete registry: {err}")
            return None

    def _save_pending_deletes(self, pending: Dict[str, List[str]]) -> None:
        path = self._pending_deletes_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), prefix=".pending_del_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
                json.dump(pending, tmp_file, sort_keys=True)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_path, path)
            _fsync_parent_dir(path.parent)
        except Exception:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            raise

    def _read_catalog_state(
        self, collection_name: str
    ) -> Tuple[Optional[bool], List[str], Set[str]]:
        """Inspect chroma.sqlite3 read-only for collection presence and vector segment UUIDs.

        Returns:
            (exists, vector_segment_ids, all_active_segment_ids)
            exists is None when the catalog state cannot be determined safely.
        """
        sqlite_path = Path(self.persist_dir) / "chroma.sqlite3"
        if not sqlite_path.exists():
            return False, [], set()

        conn = None
        try:
            sqlite_uri = f"{sqlite_path.resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(sqlite_uri, uri=True, timeout=5.0)
            col_rows = conn.execute(
                "SELECT id FROM collections WHERE name = ?",
                (collection_name,),
            ).fetchall()
            # Only treat segments owned by a live collection row as active, so an orphaned
            # segment row left behind after a partial delete is not protected indefinitely.
            active_seg_rows = conn.execute(
                "SELECT s.id FROM segments s "
                "INNER JOIN collections c ON s.collection = c.id"
            ).fetchall()
            active_segment_ids = {str(r[0]) for r in active_seg_rows if r and r[0]}

            if not col_rows:
                return False, [], active_segment_ids

            col_ids = [str(r[0]) for r in col_rows if r and r[0]]
            placeholders = ",".join("?" for _ in col_ids)
            seg_rows = conn.execute(
                f"SELECT id FROM segments WHERE collection IN ({placeholders}) AND scope = 'VECTOR'",
                tuple(col_ids),
            ).fetchall()
            vector_seg_ids = [str(r[0]) for r in seg_rows if r and r[0] and _is_valid_uuid(str(r[0]))]
            return True, vector_seg_ids, active_segment_ids
        except Exception as err:
            logger.warning(
                f"[VectorStore] Failed to inspect ChromaDB catalog for '{collection_name}': {err}"
            )
            return None, [], set()
        finally:
            if conn is not None:
                conn.close()

    def _read_all_collection_segment_ids(self, collection_name: str) -> Optional[List[str]]:
        """Return all segment UUIDs (VECTOR and METADATA) belonging to collection_name.

        Returns None when the SQLite catalog exists but cannot be read safely.
        """
        sqlite_path = Path(self.persist_dir) / "chroma.sqlite3"
        if not sqlite_path.exists():
            return []
        conn = None
        try:
            sqlite_uri = f"{sqlite_path.resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(sqlite_uri, uri=True, timeout=5.0)
            col_rows = conn.execute(
                "SELECT id FROM collections WHERE name = ?",
                (collection_name,),
            ).fetchall()
            if not col_rows:
                return []
            col_ids = [str(r[0]) for r in col_rows if r and r[0]]
            placeholders = ",".join("?" for _ in col_ids)
            seg_rows = conn.execute(
                f"SELECT id FROM segments WHERE collection IN ({placeholders})",
                tuple(col_ids),
            ).fetchall()
            return [str(r[0]) for r in seg_rows if r and r[0] and _is_valid_uuid(str(r[0]))]
        except Exception as err:
            logger.warning(
                f"[VectorStore] Failed to read all segment IDs for '{collection_name}': {err}"
            )
            return None
        finally:
            if conn is not None:
                conn.close()

    def _read_collection_queue_topics(self, collection_name: str) -> Optional[List[str]]:
        """Return persistent embeddings_queue topics belonging to collection_name.

        Returns None when the SQLite catalog exists but cannot be read safely.
        """
        sqlite_path = Path(self.persist_dir) / "chroma.sqlite3"
        if not sqlite_path.exists():
            return []
        conn = None
        try:
            sqlite_uri = f"{sqlite_path.resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(sqlite_uri, uri=True, timeout=5.0)
            tables = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            if "collections" not in tables:
                return []

            topics: List[str] = []
            col_rows = conn.execute(
                "SELECT id FROM collections WHERE name = ?",
                (collection_name,),
            ).fetchall()
            for (col_id,) in col_rows:
                if not col_id or not _is_valid_uuid(str(col_id)):
                    continue
                col_id_str = str(col_id)
                if "embeddings_queue" in tables:
                    q_rows = conn.execute(
                        "SELECT DISTINCT topic FROM embeddings_queue WHERE topic LIKE ?",
                        (f"%/{col_id_str}",),
                    ).fetchall()
                    for (topic,) in q_rows:
                        if _extract_queue_topic_collection_id(str(topic)) == col_id_str:
                            topics.append(str(topic))
                # Always include Chroma's canonical persistent topic in case rows are enqueued
                # after this snapshot or tenant/db tables differ across ChromaDB versions.
                topics.append(f"persistent://default/default/{col_id_str}")
            return list(dict.fromkeys(topics))
        except Exception as err:
            logger.warning(
                f"[VectorStore] Failed to read queue topics for '{collection_name}': {err}"
            )
            return None
        finally:
            if conn is not None:
                conn.close()

    def _confirm_collection_absent(self, collection_name: str) -> Tuple[bool, Set[str]]:
        """Verify collection absence in both SQLite catalog and Chroma client API."""
        exists, _, active_segment_ids = self._read_catalog_state(collection_name)
        if exists is not False:
            return False, active_segment_ids

        try:
            col = self.client.get_collection(name=collection_name)
            if col is not None:
                return False, active_segment_ids
            return True, active_segment_ids
        except Exception as err:
            if _is_exact_collection_not_found(err, collection_name):
                return True, active_segment_ids
            logger.warning(
                f"[VectorStore] Could not confirm absence of collection '{collection_name}': {err}"
            )
            return False, active_segment_ids

    def _remove_orphaned_segment_dirs(
        self, segment_ids: List[str], active_segment_ids: Set[str]
    ) -> List[str]:
        """Remove physical segment directories no longer referenced by any active collection.

        Returns the list of segment IDs that could not be removed and must be retried.
        """
        remaining: List[str] = []
        base_dir = Path(self.persist_dir).resolve()
        for seg_id in segment_ids:
            if not _is_valid_uuid(seg_id):
                continue
            if seg_id in active_segment_ids:
                logger.warning(
                    f"[VectorStore] Refusing to delete segment '{seg_id}' because an active collection references it."
                )
                continue

            seg_dir = (base_dir / seg_id).resolve()
            if seg_dir.parent != base_dir:
                logger.warning(f"[VectorStore] Refusing to delete unexpected segment path '{seg_dir}'.")
                continue

            if not seg_dir.exists():
                continue

            try:
                shutil.rmtree(seg_dir)
            except FileNotFoundError:
                continue
            except OSError as err:
                logger.warning(
                    f"[VectorStore] Could not remove vector segment directory '{seg_dir}': {err}"
                )
                remaining.append(seg_id)

        return remaining

    def _cleanup_orphaned_sqlite_metadata(
        self,
        segment_ids: List[str],
        active_segment_ids: Set[str],
        queue_topics: Optional[List[str]] = None,
    ) -> List[str]:
        """Finish interrupted ChromaDB SQLite cleanup for orphaned segments and queue topics.

        ChromaDB 0.4.24 commits collection-row removal before deleting segment rows,
        embeddings, metadata, full-text rows, and embeddings_queue topics in separate
        steps. If an intermediate step fails, a retry finds the collection absent and
        would otherwise report success while orphaned document text or queued records
        remain in SQLite. Never touches active collections or their segments/topics.

        Returns segment IDs and/or queue topics whose SQLite cleanup could not be
        completed and must be retried.
        """
        orphan_ids = [
            seg_id
            for seg_id in segment_ids
            if _is_valid_uuid(seg_id) and seg_id not in active_segment_ids
        ]
        candidate_topics = [
            t for t in (queue_topics or []) if _extract_queue_topic_collection_id(t) is not None
        ]
        if not orphan_ids and not candidate_topics:
            return []

        sqlite_path = Path(self.persist_dir) / "chroma.sqlite3"
        if not sqlite_path.exists():
            return []

        conn = None
        try:
            conn = sqlite3.connect(str(sqlite_path), timeout=5.0)
            tables = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
                ).fetchall()
            }
            if orphan_ids:
                placeholders = ",".join("?" for _ in orphan_ids)
                params = tuple(orphan_ids)
                if "embeddings" in tables:
                    if "embedding_fulltext_search" in tables:
                        conn.execute(
                            "DELETE FROM embedding_fulltext_search "
                            f"WHERE rowid IN (SELECT id FROM embeddings WHERE segment_id IN ({placeholders}))",
                            params,
                        )
                    if "embedding_metadata" in tables:
                        conn.execute(
                            "DELETE FROM embedding_metadata "
                            f"WHERE id IN (SELECT id FROM embeddings WHERE segment_id IN ({placeholders}))",
                            params,
                        )
                    if "embedding_metadata_array" in tables:
                        conn.execute(
                            "DELETE FROM embedding_metadata_array "
                            f"WHERE id IN (SELECT id FROM embeddings WHERE segment_id IN ({placeholders}))",
                            params,
                        )
                    conn.execute(
                        f"DELETE FROM embeddings WHERE segment_id IN ({placeholders})",
                        params,
                    )
                if "segment_metadata" in tables:
                    conn.execute(
                        f"DELETE FROM segment_metadata WHERE segment_id IN ({placeholders})",
                        params,
                    )
                if "max_seq_id" in tables:
                    conn.execute(
                        f"DELETE FROM max_seq_id WHERE segment_id IN ({placeholders})",
                        params,
                    )
                if "segments" in tables:
                    conn.execute(
                        f"DELETE FROM segments WHERE id IN ({placeholders}) "
                        "AND NOT EXISTS (SELECT 1 FROM collections c WHERE c.id = segments.collection)",
                        params,
                    )

            if candidate_topics and "embeddings_queue" in tables:
                active_collection_ids: Set[str] = set()
                if "collections" in tables:
                    active_collection_ids = {
                        str(r[0])
                        for r in conn.execute("SELECT id FROM collections").fetchall()
                        if r and r[0]
                    }
                orphan_topics = [
                    topic
                    for topic in candidate_topics
                    if _extract_queue_topic_collection_id(topic) not in active_collection_ids
                ]
                for topic in orphan_topics:
                    col_id = _extract_queue_topic_collection_id(topic)
                    if "collections" in tables:
                        conn.execute(
                            "DELETE FROM embeddings_queue WHERE topic = ? "
                            "AND NOT EXISTS (SELECT 1 FROM collections c WHERE c.id = ?)",
                            (topic, col_id),
                        )
                    else:
                        conn.execute(
                            "DELETE FROM embeddings_queue WHERE topic = ?",
                            (topic,),
                        )
            conn.commit()
            return []
        except (sqlite3.Error, OSError) as err:
            if conn is not None:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
            logger.warning(
                f"[VectorStore] Could not finish orphaned SQLite metadata/queue cleanup: {err}"
            )
            return list(dict.fromkeys(orphan_ids + candidate_topics))
        finally:
            if conn is not None:
                conn.close()

    def get_or_create_collection(self, name: str, space: str = "cosine"):
        """Get an existing ChromaDB collection or create one if it does not exist."""
        if not self.client:
            return None
        return self.client.get_or_create_collection(
            name=name,
            metadata={"hnsw:space": space}
        )

    def get_collection(self, name: str):
        """Get an existing ChromaDB collection by name."""
        if not self.client:
            return None
        return self.client.get_collection(name=name)

    def add_document_chunks(
        self, collection_name: str, chunks: List[Any], document_id: int
    ) -> int:
        """Embed and insert text chunks into ChromaDB with enriched metadata."""
        if not chunks or not self.client:
            return 0

        start_time = time.time()
        try:
            collection = self.get_or_create_collection(name=collection_name)
            if not collection:
                return 0

            valid_chunks = [chunk for chunk in chunks if getattr(chunk, "page_content", "").strip()]
            if not valid_chunks:
                return 0

            texts = [chunk.page_content.strip() for chunk in valid_chunks]
            embeddings = embedding_service.embed_documents(texts)
            ids = [f"doc_{document_id}_chunk_{i}" for i in range(len(valid_chunks))]

            metadatas = []
            for i, chunk in enumerate(valid_chunks):
                meta = getattr(chunk, "metadata", {}) or {}
                text_val = getattr(chunk, "page_content", "")
                page_num = 1
                if "--- [Page " in text_val:
                    try:
                        page_num = int(text_val.split("--- [Page ")[1].split("]")[0])
                    except Exception:
                        page_num = 1

                metadatas.append({
                    "document_id": document_id,
                    "chunk_index": i,
                    "page_number": page_num,
                    "source": meta.get("source", "")
                })

            collection.add(
                ids=ids,
                embeddings=embeddings,
                documents=texts,
                metadatas=metadatas
            )

            elapsed_ms = round((time.time() - start_time) * 1000, 2)
            total_vecs = collection.count() if collection else len(texts)
            logger.info(
                f"\n========================\n"
                f"VECTOR STORE\n"
                f"Collection: {collection_name}\n"
                f"Chunks inserted: {len(texts)}\n"
                f"Total vectors: {total_vecs}\n"
                f"Time: {elapsed_ms}ms\n"
                f"========================"
            )
            return len(texts)

        except Exception as e:
            logger.error(f"[VectorStore] Error adding chunks for doc_id={document_id}: {e}", exc_info=True)
            return 0

    def query_collection(
        self,
        collection_name: str,
        query_embeddings: List[List[float]],
        n_results: int = 10,
        include: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        """Perform a raw vector query against ChromaDB."""
        if not self.client:
            return {}

        collection = self.get_collection(name=collection_name)
        if not collection:
            raise KeyError(f"Collection '{collection_name}' not found")

        include_fields = include or ["documents", "metadatas", "distances"]
        return collection.query(
            query_embeddings=query_embeddings,
            n_results=n_results,
            include=include_fields
        )

    def delete_collection(self, collection_name: str) -> bool:
        """Remove collection and its physical vector segment directories safely.

        Tracks vector segment UUIDs durably before calling ChromaDB delete so a
        partial failure (e.g., catalog row removed while segment files remain)
        stays retryable and never reports false success.

        Returns True only when collection absence and segment cleanup are confirmed.
        """
        if not self.client or not collection_name:
            return False

        with self._registry_lock():
            # Load pending registry and durably persist cleanup intent BEFORE inspecting
            # the catalog so transient catalog read failures still remain retryable.
            pending = self._load_pending_deletes()
            if pending is None:
                logger.warning(
                    f"[VectorStore] Aborting delete for '{collection_name}' because pending cleanup registry is unreadable."
                )
                return False

            if collection_name not in pending:
                pending[collection_name] = []
                try:
                    self._save_pending_deletes(pending)
                except OSError as err:
                    logger.warning(
                        f"[VectorStore] Could not persist initial cleanup intent for '{collection_name}': {err}"
                    )
                    return False

            exists_before, seg_ids_before, _ = self._read_catalog_state(collection_name)
            if exists_before is None:
                return False

            all_seg_ids = self._read_all_collection_segment_ids(collection_name)
            if all_seg_ids is None:
                return False
            queue_topics_before = self._read_collection_queue_topics(collection_name)
            if queue_topics_before is None:
                return False

            existing_entries = pending.get(collection_name, [])
            existing_seg_ids = [v for v in existing_entries if _is_valid_uuid(v)]
            existing_topics = [
                v for v in existing_entries if _extract_queue_topic_collection_id(v) is not None
            ]
            tracked_seg_ids = list(dict.fromkeys(existing_seg_ids + seg_ids_before + all_seg_ids))
            tracked_topics = list(dict.fromkeys(existing_topics + queue_topics_before))
            tracked_entries = list(dict.fromkeys(tracked_seg_ids + tracked_topics))

            # Durably record segment UUIDs and queue topics atomically before invoking client
            # deletion so retries retain exact ownership even after a partial failure/crash.
            if tracked_entries:
                pending[collection_name] = tracked_entries
                try:
                    self._save_pending_deletes(pending)
                except OSError as err:
                    logger.warning(
                        f"[VectorStore] Could not persist pending cleanup for '{collection_name}': {err}"
                    )
                    return False

            try:
                self.client.delete_collection(name=collection_name)
            except Exception as err:
                if not _is_exact_collection_not_found(err, collection_name):
                    logger.warning(
                        f"[VectorStore] Could not delete collection '{collection_name}': {err}"
                    )
                    return False

            absent_confirmed, active_segment_ids = self._confirm_collection_absent(collection_name)
            if not absent_confirmed:
                logger.warning(
                    f"[VectorStore] Collection '{collection_name}' deletion could not be confirmed absent."
                )
                return False

            remaining_dir_ids = self._remove_orphaned_segment_dirs(
                tracked_seg_ids, active_segment_ids
            )
            remaining_sql_items = self._cleanup_orphaned_sqlite_metadata(
                tracked_seg_ids, active_segment_ids, tracked_topics
            )
            remaining_entries = list(dict.fromkeys(remaining_dir_ids + remaining_sql_items))
            if remaining_entries:
                pending[collection_name] = remaining_entries
                try:
                    self._save_pending_deletes(pending)
                except OSError as err:
                    logger.warning(
                        f"[VectorStore] Could not update pending cleanup for '{collection_name}': {err}"
                    )
                return False

            if collection_name in pending:
                pending.pop(collection_name, None)
                try:
                    self._save_pending_deletes(pending)
                except OSError as err:
                    logger.warning(
                        f"[VectorStore] Could not clear pending cleanup entry for '{collection_name}': {err}"
                    )
                    return False

            logger.info(f"[VectorStore] Successfully deleted collection '{collection_name}'.")
            return True

    def list_pending_deletes(self) -> List[str]:
        """Return collection names currently tracked for pending cleanup retry."""
        with self._registry_lock():
            pending = self._load_pending_deletes()
            if not pending:
                return []
            return list(pending.keys())

    def count_vectors(self, collection_name: str) -> int:
        """Return total number of vectors in a collection."""
        if not self.client:
            return 0
        try:
            col = self.get_collection(name=collection_name)
            return col.count() if col else 0
        except Exception:
            return 0

vector_store_service = ChromaVectorStore()
