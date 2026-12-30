"""Regression tests for Wave 4B-6: DOCX compression allowlist & ChromaDB queue cleanup.

Covers:
1. DOCX compression allowlist (CWE-409):
   - Valid standard DOCX (DEFLATED) passes.
   - ZIP_STORED entries pass.
   - ZIP_LZMA entries rejected BEFORE zf.open() / decompression.
   - ZIP_BZIP2 entries rejected BEFORE zf.open() / decompression.
   - Unsupported compression method IDs rejected before reading.
   - Malformed ZIP archives and invalid size metadata fail safely.
2. ChromaDB embeddings_queue cleanup consistency:
   - Successful complete deletion removes collection, segments, metadata, and queue rows.
   - Partial deletion leaving embeddings_queue records stays retryable and completes on retry.
   - SQLite cleanup failure preserves pending entry (segments + queue topic) and returns False.
   - Poisoned pending entry containing an active collection's queue topic never deletes active rows.
   - Concurrent deletion attempts remain safe and idempotent.
"""

import sqlite3
import sys
import tempfile
import threading
import uuid
import zipfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import docx

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.isolated_env import get_isolated_db_path, setup_isolated_test_env

setup_isolated_test_env()

from app.core.config import PROJECT_ROOT, settings
from app.rag.parsing.parser import _validate_docx_archive, document_parser
from app.rag.vectorstore.chroma import ChromaVectorStore


def test_wave4b6_uses_isolated_database():
    isolated_db = get_isolated_db_path()
    assert isolated_db is not None
    prod_db = (PROJECT_ROOT / "data" / "docmind.db").resolve()
    configured_db = Path(settings.DATABASE_URL.replace("sqlite:///", "")).resolve()
    assert configured_db == isolated_db.resolve()
    assert configured_db != prod_db


def test_docx_valid_standard_and_stored_and_deflated_pass():
    with tempfile.TemporaryDirectory() as tmpdir:
        # Standard python-docx file (DEFLATED)
        std_path = Path(tmpdir) / "standard.docx"
        d = docx.Document()
        d.add_paragraph("Standard DOCX content for Wave 4B-6.")
        d.save(str(std_path))
        _validate_docx_archive(str(std_path))
        assert "Standard DOCX content" in document_parser.extract_text(str(std_path))

        # Mixed ZIP_STORED and ZIP_DEFLATED entries pass validation
        mixed_path = Path(tmpdir) / "mixed.docx"
        with zipfile.ZipFile(str(std_path), "r") as src, zipfile.ZipFile(str(mixed_path), "w") as dst:
            for idx, info in enumerate(src.infolist()):
                data = src.read(info.filename)
                comp = zipfile.ZIP_STORED if idx % 2 == 0 else zipfile.ZIP_DEFLATED
                out_info = zipfile.ZipInfo(info.filename)
                out_info.compress_type = comp
                dst.writestr(out_info, data)
        _validate_docx_archive(str(mixed_path))
        assert "Standard DOCX content" in document_parser.extract_text(str(mixed_path))


def test_docx_rejects_lzma_bzip2_and_unsupported_before_open():
    with tempfile.TemporaryDirectory() as tmpdir:
        # Create archives with prohibited compression methods
        for label, comp_type in (
            ("lzma", zipfile.ZIP_LZMA),
            ("bzip2", zipfile.ZIP_BZIP2),
        ):
            bad_path = Path(tmpdir) / f"{label}.docx"
            with zipfile.ZipFile(str(bad_path), "w", compression=comp_type) as zf:
                zf.writestr("word/document.xml", b"<w:document>" + b"A" * 1024 + b"</w:document>")

            # zf.open() MUST never be called for prohibited compression methods
            with (
                patch.object(zipfile.ZipFile, "open", side_effect=AssertionError("Must not open LZMA/BZIP2")),
                patch("app.rag.parsing.parser.docx.Document") as mock_doc,
            ):
                try:
                    _validate_docx_archive(str(bad_path))
                    raise AssertionError(f"Expected ValueError for {label} DOCX")
                except ValueError as err:
                    assert "compression method" in str(err).lower()
                assert document_parser.extract_text(str(bad_path)) == ""
                mock_doc.assert_not_called()

        # Unsupported numeric compression method rejected prior to opening
        unsup_path = Path(tmpdir) / "unsupported.docx"
        with zipfile.ZipFile(str(unsup_path), "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("word/document.xml", b"<w:document/>")

        orig_infolist = zipfile.ZipFile.infolist

        def _fake_infolist(self):
            infos = orig_infolist(self)
            infos[0].compress_type = 99
            return infos

        with (
            patch.object(zipfile.ZipFile, "infolist", _fake_infolist),
            patch.object(zipfile.ZipFile, "open", side_effect=AssertionError("Must not open unsupported method")),
        ):
            try:
                _validate_docx_archive(str(unsup_path))
                raise AssertionError("Expected ValueError for unsupported compression method")
            except ValueError as err:
                assert "99" in str(err)


def test_docx_malformed_and_negative_size_metadata_rejected():
    with tempfile.TemporaryDirectory() as tmpdir:
        malformed = Path(tmpdir) / "broken.docx"
        malformed.write_bytes(b"PK\x03\x04not-a-valid-zip-archive")
        try:
            _validate_docx_archive(str(malformed))
            raise AssertionError("Expected ValueError for malformed archive")
        except ValueError:
            pass

        valid = Path(tmpdir) / "meta.docx"
        with zipfile.ZipFile(str(valid), "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("word/document.xml", b"<w:document/>")

        orig_infolist = zipfile.ZipFile.infolist

        def _neg_size(self):
            infos = orig_infolist(self)
            infos[0].file_size = -1
            return infos

        with patch.object(zipfile.ZipFile, "infolist", _neg_size):
            try:
                _validate_docx_archive(str(valid))
                raise AssertionError("Expected ValueError for negative file_size")
            except ValueError as err:
                assert "invalid entry size metadata" in str(err).lower()


def test_chroma_queue_cleanup_on_interrupted_delete_and_retry():
    with tempfile.TemporaryDirectory() as tmpdir:
        with patch.object(settings, "CHROMADB_DIR", tmpdir):
            store = ChromaVectorStore()
            try:
                active = store.get_or_create_collection("active_queue_keep")
                active.add(
                    ids=["a1"],
                    embeddings=[[0.1, 0.2, 0.3]],
                    documents=["ACTIVE_QUEUE_DOC"],
                    metadatas=[{"k": "keep"}],
                )

                victim = store.get_or_create_collection("victim_queue_col")
                victim.add(
                    ids=["v1"],
                    embeddings=[[0.4, 0.5, 0.6]],
                    documents=["VICTIM_QUEUE_SECRET"],
                    metadatas=[{"k": "drop"}],
                )

                active_topics = store._read_collection_queue_topics("active_queue_keep")
                victim_topics = store._read_collection_queue_topics("victim_queue_col")
                assert active_topics and victim_topics
                victim_topic = victim_topics[0]
                active_topic = active_topics[0]

                sqlite_path = Path(tmpdir) / "chroma.sqlite3"
                with closing(sqlite3.connect(str(sqlite_path))) as conn:
                    before_q = conn.execute(
                        "SELECT COUNT(*) FROM embeddings_queue WHERE topic = ?",
                        (victim_topic,),
                    ).fetchone()[0]
                    assert before_q > 0

                # Simulate ChromaDB 0.4.24 partial delete: collection row deleted,
                # while embeddings_queue records remain behind (delete_topic failed).
                victim_segs = store._read_all_collection_segment_ids("victim_queue_col")
                assert victim_segs is not None
                store._save_pending_deletes({"victim_queue_col": list(dict.fromkeys(victim_segs + victim_topics))})
                with closing(sqlite3.connect(str(sqlite_path))) as conn:
                    conn.execute("DELETE FROM collections WHERE name = 'victim_queue_col'")
                    conn.commit()

                # Simulate SQLite cleanup failure -> must return False and preserve pending entry
                with patch.object(
                    store,
                    "_cleanup_orphaned_sqlite_metadata",
                    return_value=list(dict.fromkeys(victim_segs + victim_topics)),
                ):
                    assert store.delete_collection("victim_queue_col") is False
                assert "victim_queue_col" in store.list_pending_deletes()

                # Poison pending list with active collection's queue topic -> active queue MUST survive
                pending = store._load_pending_deletes()
                pending["victim_queue_col"] = list(dict.fromkeys(pending["victim_queue_col"] + active_topics))
                store._save_pending_deletes(pending)

                # Retry completes queue + metadata + segment cleanup
                assert store.delete_collection("victim_queue_col") is True
                assert "victim_queue_col" not in store.list_pending_deletes()
                # Idempotent repeated delete
                assert store.delete_collection("victim_queue_col") is True

                with closing(sqlite3.connect(str(sqlite_path))) as conn:
                    after_victim_q = conn.execute(
                        "SELECT COUNT(*) FROM embeddings_queue WHERE topic = ?",
                        (victim_topic,),
                    ).fetchone()[0]
                    after_active_q = conn.execute(
                        "SELECT COUNT(*) FROM embeddings_queue WHERE topic = ?",
                        (active_topic,),
                    ).fetchone()[0]
                    assert after_victim_q == 0
                    assert after_active_q > 0
                assert store.count_vectors("active_queue_keep") == 1
            finally:
                close_fn = getattr(store.client, "close", None)
                if callable(close_fn):
                    close_fn()


def test_chroma_concurrent_deletions_preserve_active_collection():
    with tempfile.TemporaryDirectory() as tmpdir:
        with patch.object(settings, "CHROMADB_DIR", tmpdir):
            s1 = ChromaVectorStore()
            s2 = ChromaVectorStore()
            try:
                keep = s1.get_or_create_collection("keep_concurrent")
                keep.add(ids=["k1"], embeddings=[[0.1, 0.2, 0.3]], documents=["KEEP_ME"])
                target = s1.get_or_create_collection("target_concurrent")
                target.add(ids=["t1"], embeddings=[[0.4, 0.5, 0.6]], documents=["DELETE_ME"])

                results: list[bool] = []
                errors: list[Exception] = []

                def _del(store):
                    try:
                        results.append(store.delete_collection("target_concurrent"))
                    except Exception as exc:
                        errors.append(exc)

                t1 = threading.Thread(target=_del, args=(s1,))
                t2 = threading.Thread(target=_del, args=(s2,))
                t1.start()
                t2.start()
                t1.join(timeout=10.0)
                t2.join(timeout=10.0)
                assert not errors, errors
                assert results == [True, True]
                assert "target_concurrent" not in s1.list_pending_deletes()
                assert s1.count_vectors("keep_concurrent") == 1
            finally:
                for s in (s1, s2):
                    if s.client is not None:
                        close_fn = getattr(s.client, "close", None)
                        if callable(close_fn):
                            close_fn()


if __name__ == "__main__":
    tests = [
        test_wave4b6_uses_isolated_database,
        test_docx_valid_standard_and_stored_and_deflated_pass,
        test_docx_rejects_lzma_bzip2_and_unsupported_before_open,
        test_docx_malformed_and_negative_size_metadata_rejected,
        test_chroma_queue_cleanup_on_interrupted_delete_and_retry,
        test_chroma_concurrent_deletions_preserve_active_collection,
    ]
    for fn in tests:
        print(f"--- Running {fn.__name__} ---")
        fn()
        print(f"✓ {fn.__name__} PASSED")
    print(f"\nALL {len(tests)} WAVE 4B-6 DOCX & CHROMA TESTS PASSED!")
