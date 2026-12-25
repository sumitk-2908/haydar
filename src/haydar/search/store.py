"""
ChromaDB vector store wrapper for Haydar.
"""
from __future__ import annotations

import os
import threading
from contextlib import suppress
from typing import Any

from haydar.config import DB_DIR, MODELS_DIR, HaydarConfig
from haydar.models import _model_cache_name as _model_cache_name
from haydar.models import local_snapshot

# Populated lazily inside VectorStore.__init__ so importing this module never
# pays ChromaDB/PyTorch import cost, while remaining patchable in unit tests.
chromadb: Any = None
SentenceTransformerEmbeddingFunction: Any = None


def _classify_storage_error(exc: Exception, operation: str) -> tuple[str, str]:
    """Map storage failures to bounded, safe user messages and remedies."""
    detail = str(exc).lower()
    if isinstance(exc, PermissionError) or "permission" in detail or "access is denied" in detail:
        return (
            f"The vector database at {DB_DIR} cannot be accessed.",
            "Check folder permissions and close other Haydar processes, then try again.",
        )
    if "lock" in detail or "in use" in detail or "busy" in detail:
        return (
            f"The vector database at {DB_DIR} is currently in use.",
            "Close other Haydar processes and try again.",
        )
    if "corrupt" in detail or "malformed" in detail or "not a database" in detail:
        return (
            f"The vector database at {DB_DIR} is corrupt.",
            "Run `haydar-cli.exe reindex` to recreate the database; your files are unaffected.",
        )
    return (
        f"The vector database {operation} failed.",
        "Check available disk space and the full log, then try again.",
    )


class VectorStoreError(Exception):
    """A bounded user-facing vector-store failure with an actionable hint."""

    def __init__(self, message: str, hint: str | None = None):
        super().__init__(message)
        self.hint = hint


class VectorStore:
    # SentenceTransformerEmbeddingFunction shares models across store instances.
    # Give queued searches a turn between bounded inference calls.
    _embed_lock = threading.RLock()
    _query_gate = threading.Lock()

    def __init__(
        self, config: HaydarConfig, allow_download: bool = False
    ) -> None:
        from haydar.ownership import store_ownership

        self._release = store_ownership(self, "Haydar semantic search")
        try:
            self._open(config, allow_download)
        except BaseException:
            if hasattr(self, "client"):
                self.close()
            else:
                self._release()
            raise

    def _open(self, config: HaydarConfig, allow_download: bool) -> None:
        from haydar.search.generations import (
            active_config,
            active_dir,
            guard_initial,
            manifest,
        )

        self.root = active_dir()
        active = manifest()
        config = active_config(config)
        self.config = config

        # Ensure sentence-transformers caches models in our directory. Done here
        # (not at import time) so importing this module has no global side effects.
        os.environ["SENTENCE_TRANSFORMERS_HOME"] = str(MODELS_DIR)

        if allow_download and not active:
            from haydar.setup import _default_model_prefetcher

            _default_model_prefetcher(config.embedding_model, MODELS_DIR, None, None)
        snapshot = local_snapshot(config.embedding_model, MODELS_DIR, active.get("revision"))
        if snapshot is None:
            raise VectorStoreError(
                "The verified embedding model was not found locally. Run Repair / Rebuild.",
                hint="Run haydar-cli.exe init for setup or reindex --yes to repair.",
            )

        # Heavy AI/DB libraries are imported lazily here so launching the Qt
        # onboarding or search window never pays ChromaDB/PyTorch import cost.
        global chromadb, SentenceTransformerEmbeddingFunction
        if chromadb is None:
            import chromadb as _chromadb

            chromadb = _chromadb
        if SentenceTransformerEmbeddingFunction is None:
            from chromadb.utils.embedding_functions import (
                SentenceTransformerEmbeddingFunction as _SentenceTransformerEF,
            )

            SentenceTransformerEmbeddingFunction = _SentenceTransformerEF

        try:
            if active and not (self.root / "chroma.sqlite3").is_file():
                raise RuntimeError("Missing collection. Run Repair.")
            self.client = chromadb.PersistentClient(path=str(self.root))
        except Exception as exc:
            message, hint = _classify_storage_error(exc, "could not be opened")
            raise VectorStoreError(message, hint=hint) from exc

        try:
            self.embedding_function = SentenceTransformerEmbeddingFunction(
                model_name=str(snapshot.resolve()), local_files_only=True, trust_remote_code=False
            )
        except Exception as exc:
            hint = (
                "Please check your internet connection and try again."
                if allow_download
                else "Run `haydar-cli.exe init` to download the embedding model."
            )
            raise VectorStoreError(
                f"The embedding model '{config.embedding_model}' could not be loaded.",
                hint=hint,
            ) from exc

        try:
            model = getattr(self.embedding_function, "_model", None)
            if model is not None:
                self.revision = snapshot.name
                self.tokenizer = type(model.tokenizer).__name__
                if active.get("chunk_policy") != "word-spans-v1":
                    from copy import deepcopy

                    # Never mutate the shared tokenizer used by concurrent queries.
                    backend = deepcopy(model.tokenizer.backend_tokenizer)
                    backend.no_padding()
                    backend.no_truncation()
                    self.content_limit = min(model.max_seq_length, model.tokenizer.model_max_length) - (
                        model.tokenizer.num_special_tokens_to_add(pair=False)
                    )
                    if self.content_limit < 1:
                        raise ValueError("Model has no room for content tokens")
                    self.offsets = lambda text: backend.encode(text, add_special_tokens=False).offsets
            else:
                self.revision = type(self.embedding_function).__qualname__
                self.tokenizer = self.revision
            if active:
                if (self.revision != active["revision"] or self.tokenizer != active["tokenizer"]
                        or active["dimension"] != self.embed_probe()):
                    raise RuntimeError("Model changed. Rebuild the index.")
                self.collection = self.client.get_collection(
                    name="haydar_files", embedding_function=self.embedding_function
                )
            else:
                self.collection = self.client.get_or_create_collection(
                    name="haydar_files", embedding_function=self.embedding_function,
                    metadata={"hnsw:space": "cosine"}
                )
                if hasattr(self, "content_limit"):
                    guard_initial(config, self)
        except Exception as exc:
            message, hint = _classify_storage_error(exc, "collection initialization")
            raise VectorStoreError(message, hint=hint) from exc

    def close(self):
        if self._release.alive:
            try:
                self.client.close()
            finally:
                self._release()

    def embed_probe(self, text: str = "haydar embedding probe") -> int:
        """Prove the configured model can actually embed text; return its dimension.

        Constructing the embedding function is not sufficient evidence that the
        model is usable — a partially downloaded snapshot can import cleanly and
        then fail on first use. Setup calls this so that failure surfaces during
        provisioning rather than on the user's first search.
        """
        with self._embed_lock:
            vectors = self.embedding_function([text])
        if not vectors or len(vectors) != 1 or len(vectors[0]) == 0:
            raise VectorStoreError(
                f"The embedding model '{self.config.embedding_model}' returned no "
                "usable output.",
                hint="Try setup again to re-download the model.",
            )
        return len(vectors[0])

    def verify_readable(self) -> None:
        """Run bounded count and query capability checks against the collection.

        This never writes and never clears: an existing user's index must be
        readable after an upgrade without being rebuilt.
        """
        self.collection.count()
        # A query against an empty collection is valid and returns no ids, which
        # is exactly the check we want: it exercises the read path end to end
        # without depending on any indexed content.
        self.collection.query(query_texts=["haydar readiness probe"], n_results=1)

    def add_documents(self, ids: list[str], documents: list[str], metadatas: list[dict]) -> None:
        """Add documents to the collection."""
        if not ids:
            return
        cap = min(16, self.client.get_max_batch_size())
        for start in range(0, len(ids), cap):
            # A queued query owns this gate while waiting for the current slice.
            with self._query_gate:
                pass
            with self._embed_lock:
                self.collection.upsert(ids=ids[start:start+cap], documents=documents[start:start+cap],
                                       metadatas=metadatas[start:start+cap])

    def _delete_where(self, where):
        cap = min(256, self.client.get_max_batch_size())
        while True:
            ids = self.collection.get(where=where, include=[], limit=cap)["ids"]
            if ids:
                self.collection.delete(ids=ids)
            if len(ids) < cap:
                return

    def delete_by_filepath(self, filepath: str) -> None:
        self._delete_where({"file_path": filepath})

    def delete_by_filepaths(self, filepaths: list[str]) -> None:
        for i in range(0, len(filepaths), 100):
            self._delete_where({"file_path": {"$in": filepaths[i:i+100]}})

    def purge_scope(self, config: HaydarConfig) -> None:
        """Include retired vectors with no SQLite row. Deletion shifts later pages."""
        from pathlib import Path

        offset = 0
        cap = min(256, self.client.get_max_batch_size())
        while True:
            page = self.collection.get(limit=cap, offset=offset, include=["metadatas"])
            if not page["ids"]:
                return
            retired = []
            for key, meta in zip(page["ids"], page["metadatas"], strict=True):
                path = Path((meta or {}).get("file_path") or "")
                if not config.allows(path, available=False) or len(meta.get("file_hash") or "") == 32:
                    retired.append(key)
            if retired:
                self.collection.delete(ids=retired)
            offset += len(page["ids"]) - len(retired)

    def query(self, query_text: str, n_results: int = 10) -> list[dict]:
        """Semantic search."""
        return self.query_with_filter(query_text, n_results=n_results)

    def query_with_filter(self, query_text: str, where_document: dict | None = None, n_results: int = 10) -> list[dict]:
        """Search with optional document content filter."""
        from haydar.search.generations import interrupted

        if interrupted(self.root):
            raise VectorStoreError("An index write was interrupted. Choose Repair / Rebuild in Settings.")
        with self._query_gate, self._embed_lock:
            results = self.collection.query(
                query_texts=[query_text],
                n_results=n_results,
                where_document=where_document,
                include=["documents", "metadatas", "distances"]
            )
        return self._format_query_results(results)

    def _format_query_results(self, results: dict) -> list[dict]:
        """Format ChromaDB query results into a list of dicts."""
        formatted_results = []
        if not results.get("ids") or not results["ids"]:
            return formatted_results

        ids = results["ids"][0]
        documents = results.get("documents", [[]])[0]
        metadatas = results.get("metadatas", [[]])[0]
        distances = (results.get("distances") or [[]])[0]

        for i in range(len(ids)):
            formatted_results.append({
                "id": ids[i],
                "document": documents[i] if documents and i < len(documents) else None,
                "metadata": metadatas[i] if metadatas and i < len(metadatas) else None,
                "distance": distances[i] if distances and i < len(distances) else None
            })

        return formatted_results

    def get_stats(self) -> dict:
        """Return stats: files_indexed, chunks_stored, db_size_bytes."""
        chunks_stored = self.collection.count()

        files_indexed = len(self.get_all_file_paths())

        db_size_bytes = 0
        if DB_DIR.exists():
            for root, _, files in os.walk(str(DB_DIR)):
                for file in files:
                    file_path = os.path.join(root, file)
                    if not os.path.islink(file_path):
                        db_size_bytes += os.path.getsize(file_path)

        return {
            "files_indexed": files_indexed,
            "chunks_stored": chunks_stored,
            "db_size_bytes": db_size_bytes
        }

    def clear(self) -> None:
        """Delete the entire collection and recreate it."""
        with suppress(ValueError):
            self.client.delete_collection("haydar_files")

        self.collection = self.client.get_or_create_collection(
            name="haydar_files",
            embedding_function=self.embedding_function,
            metadata={"hnsw:space": "cosine"}
        )

    def get_all_file_paths(self) -> set[str]:
        """Return all unique file paths in the index."""
        paths: set[str] = set()
        offset = 0
        while True:
            page = self.collection.get(limit=256, offset=offset, include=["metadatas"])
            rows = page.get("metadatas") or []
            paths.update(str(m["file_path"]) for m in rows if m and "file_path" in m)
            if len(rows) < 256:
                return paths
            offset += len(rows)

    def get_file_hash(self, filepath: str) -> str | None:
        """Get stored hash for a file path."""
        results = self.collection.get(
            where={"file_path": filepath},
            include=["metadatas"],
            limit=1
        )
        metadatas = results.get("metadatas")
        if metadatas and metadatas[0] and "file_hash" in metadatas[0]:
            return str(metadatas[0]["file_hash"])
        return None
