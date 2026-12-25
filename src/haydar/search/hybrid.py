"""Semantic ranking and streaming keyword search over configured folders."""

import logging
import os
import re
import secrets
import sqlite3
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from haydar.config import HaydarConfig, identity, is_excluded, redirected
from haydar.search.store import VectorStore

logger = logging.getLogger(__name__)

# All six frozen MiniLM negatives scored below 0.42. This only affects labels.
WEAK_MATCH_THRESHOLD = 0.42


@dataclass
class SearchResult:
    file_path: str
    filename: str
    folder: str
    file_type: str
    snippet: str
    score: float | None
    modified_time: float
    match_start: int | None = None
    passage: str = ""


class SearchError(Exception):
    pass


@dataclass
class SearchEvent:
    request_id: int | str
    status: Literal["partial", "complete", "error", "cancelled"]
    results: list[SearchResult] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str = ""


def _parse_rg_line(line: str) -> "SearchResult | None":
    """Parse one line of ripgrep --json output.

    Returns a SearchResult if the line is a match event, None otherwise.
    Never raises — all exceptions are caught and return None.
    """
    import json
    import os

    try:
        data = json.loads(line)
        if data.get("type") != "match":
            return None
        match = data.get("data", {})
        if "path" not in match or "lines" not in match:
            return None

        file_path = match["path"]["text"]
        lines = match["lines"]["text"]

        path = Path(file_path)

        try:
            mod_time = os.path.getmtime(file_path)
        except OSError:
            mod_time = 0.0

        offsets = match.get("submatches") or [{"start": 0}]
        offset = offsets[0]["start"]
        position = len(lines.encode()[:offset].decode(errors="ignore"))
        if position > 100:
            lines = "..." + lines[position - 96 :]
        snippet = re.sub(r"\s+", " ", lines).strip()
        if len(snippet) > 200:
            snippet = snippet[:200] + "..."

        return SearchResult(
            file_path=file_path,
            filename=path.name,
            folder=str(path.parent),
            file_type=path.suffix,
            snippet=snippet,
            score=1.0,
            modified_time=mod_time,
            match_start=match.get("absolute_offset", 0) + offset,
        )
    except Exception:
        return None


def _similarity(distance: float | None) -> float | None:
    """Convert cosine distance to a bounded score, preserving unknown distances."""
    return None if distance is None else max(0.0, min(1.0, 1.0 - distance))


class HybridSearch:
    def __init__(self, config: HaydarConfig, *, store: VectorStore | None = None):
        self.config = config
        self._store: VectorStore | None = store

    @property
    def store(self) -> VectorStore:
        """Lazily construct the vector store.

        Deferred so that empty queries and keyword-only searches (which don't
        touch the embedding model) work without a model present, and so any
        VectorStoreError surfaces at query time where callers can handle it.
        """
        if self._store is None:
            self._store = VectorStore(self.config)
        return self._store

    def _filename_matches(self, query: str, limit: int, cancel: threading.Event) -> list[SearchResult]:
        """Rank exact filenames above title prefixes and other title matches."""
        from haydar.search.generations import RepairRequired, active_dir

        key = query.strip().casefold()
        exact: list[SearchResult] = []
        prefixes: list[SearchResult] = []
        partial: list[SearchResult] = []
        seen: set[str] = set()
        try:
            cache = active_dir() / "haydar_cache.db"
            if not cache.is_file():
                return []
            with closing(sqlite3.connect(cache.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
                db.set_progress_handler(lambda: int(cancel.is_set()), 1000)
                # SQLite lower() only handles ASCII. Verify the basename in Python.
                sql = "SELECT filepath, mtime FROM file_cache"
                args = ()
                if key.isascii():
                    sql += " WHERE instr(lower(filepath), ?) > 0"
                    args = (key,)
                for raw, mtime in db.execute(sql, args):
                    if cancel.is_set():
                        break
                    path = Path(raw)
                    stem = path.stem.casefold()
                    if key in (path.name.casefold(), stem):
                        bucket = exact
                    elif stem.startswith(key):
                        bucket = prefixes
                    elif key in stem:
                        bucket = partial
                    else:
                        continue
                    if len(bucket) >= limit or identity(raw) in seen or not self.config.allows(path):
                        continue
                    seen.add(identity(raw))
                    bucket.append(SearchResult(
                        file_path=raw, filename=path.name, folder=str(path.parent),
                        file_type=path.suffix,
                        snippet="Exact filename match" if bucket is exact else "Filename match",
                        score=1.0 if bucket is exact else 0.9,
                        modified_time=float(mtime or 0),
                    ))
                    if len(exact) >= limit:
                        break
        except (sqlite3.Error, OSError, RepairRequired):
            logger.debug("Filename lookup unavailable", exc_info=True)
        return (exact + prefixes + partial)[:limit]

    def events(
        self,
        query: str,
        limit: int = 10,
        mode: str = "semantic",
        cancel_event: threading.Event | None = None,
        request_id: int | str | None = None,
    ) -> Iterator[SearchEvent]:
        token = request_id if request_id is not None else secrets.token_hex(4)
        cancel = cancel_event or threading.Event()
        results: list[SearchResult] = []
        warnings: list[str] = []
        try:
            self.config.refresh_scope()
            if limit < 1:
                raise SearchError("The result limit must be positive.")
            if query.strip() and self.config.roots() and not cancel.is_set():
                titles = self._filename_matches(query, limit, cancel)
                if mode not in ("keyword", "semantic"):
                    raise SearchError("Unknown search mode.")
                if len(titles) >= limit or cancel.is_set():
                    results = titles
                elif mode == "keyword":
                    results, warnings = yield from self._stream_ripgrep(
                        query, limit, cancel, token, titles
                    )
                elif mode == "semantic":
                    title_paths = {identity(r.file_path) for r in titles}
                    budget = 4096
                    size = min(limit * 3, budget)
                    while not cancel.is_set():
                        rows = self.store.query(query, n_results=size)
                        if cancel.is_set():
                            break
                        allowed = [
                            r
                            for r in rows
                            if len((r.get("metadata") or {}).get("file_hash") or "")
                            != 32
                            and self.config.allows(
                                Path((r.get("metadata") or {}).get("file_path") or "")
                            )
                        ]
                        content = self._merge_and_format([], allowed, query, limit)
                        results = (titles + [r for r in content if identity(r.file_path) not in title_paths])[:limit]
                        if (
                            len(results) >= limit
                            or len(rows) < size
                            or size >= budget
                        ):
                            break
                        size = min(size * 2, budget)
            if not cancel.is_set():
                self.config.refresh_scope()
                results = [r for r in results if self.config.allows(Path(r.file_path))]
        except Exception as exc:
            if not cancel.is_set():
                logger.error("Search failed: %s", exc, extra={"run_id": str(token)})
                hint = getattr(exc, "hint", None)
                yield SearchEvent(
                    token, "error", error=f"{exc}\n{hint}" if hint else str(exc)
                )
                return
        if cancel.is_set():
            yield SearchEvent(token, "cancelled")
        else:
            yield SearchEvent(token, "complete", results, warnings)

    def _stream_ripgrep(self, query, limit, cancel, token, titles):
        from haydar.config import HAYDAR_DIR, contains, get_rg_path

        roots = [
            root
            for root in self.config.roots()
            if not is_excluded(Path(root), self.config.excluded_patterns)
            and not redirected(Path(root))
        ]
        if not roots:
            return [], []
        for root in roots:
            if Path(root).exists() and not Path(root).is_dir():
                raise SearchError(
                    "A configured search folder is no longer a directory."
                )
        args = [
            str(get_rg_path()),
            "--no-config",
            "--json",
            "--ignore-case",
            "--max-count",
            "1",
            "--no-follow",
        ]
        for pattern in self.config.excluded_patterns:
            if re.fullmatch(r"\*?[\w. -]+", pattern):
                args.extend(["--iglob", "!" + pattern])
        for root in roots:
            if contains(root, HAYDAR_DIR):
                relative = HAYDAR_DIR.relative_to(root).as_posix()
                args.extend(["--iglob", "!/" + relative + "/**"])
        args.extend(["-e", query, "--", *roots])
        process = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        assert process.stdout is not None and process.stderr is not None
        stderr = process.stderr
        diagnostics: list[str] = []
        done = threading.Event()

        def drain():
            diagnostics.append(stderr.read(4096))
            while stderr.read(4096):
                pass

        def interrupt():
            # stdout can block indefinitely before the first match.
            while not done.wait(0.05):
                if cancel.is_set():
                    process.kill()
                    return

        reader = threading.Thread(target=drain)
        monitor = threading.Thread(target=interrupt)
        results = titles.copy()
        seen = {identity(r.file_path) for r in titles}
        last = time.monotonic()
        code = 0
        try:
            reader.start()
            monitor.start()
            for line in process.stdout:
                if cancel.is_set():
                    break
                result = _parse_rg_line(line)
                if not result or identity(result.file_path) in seen:
                    continue
                if not self.config.allows(Path(result.file_path)):
                    continue
                seen.add(identity(result.file_path))
                results.append(result)
                if len(results) >= limit:
                    break
                if len(results) % 25 == 0 or time.monotonic() - last > 0.15:
                    yield SearchEvent(token, "partial", results.copy())
                    last = time.monotonic()
            else:
                code = process.wait()
        finally:
            done.set()
            if process.poll() is None:
                process.kill()
            process.wait()
            for thread in (monitor, reader):
                if thread.ident is not None:
                    thread.join()
            process.stdout.close()
            stderr.close()
        warnings = "".join(diagnostics).strip().splitlines()
        if not cancel.is_set() and len(results) < limit and code not in (0, 1):
            if code != 2 or not results:
                raise SearchError(
                    "\n".join(warnings) or f"ripgrep exited with code {code}"
                )
            if not warnings:
                warnings.append("Some paths could not be searched.")
        return results, warnings

    def search_stream(
        self, query: str, limit: int = 10, mode: str = "semantic", cancel_event=None
    ):
        """List-batch adapter for benchmark callers."""
        for event in self.events(query, limit, mode, cancel_event):
            if event.status == "error":
                raise SearchError(event.error)
            if event.status != "cancelled":
                yield event.results

    def search(
        self, query: str, limit: int = 10, mode: str = "semantic"
    ) -> list[SearchResult]:
        results: list[SearchResult] = []
        for batch in self.search_stream(query, limit, mode):
            results = batch
        return results

    def _merge_and_format(
        self, keyword_results, semantic_results, query: str, limit: int
    ) -> list[SearchResult]:
        combined = {}

        for r in semantic_results:
            if not r.get("id"):
                continue
            score = _similarity(r.get("distance"))
            r["_score"] = score
            combined[r["id"]] = r

        for r in keyword_results:
            if not r.get("id"):
                continue
            score = _similarity(r.get("distance"))

            if r["id"] in combined:
                prior = combined[r["id"]]["_score"]
                if prior is not None:
                    combined[r["id"]]["_score"] = min(1.0, prior * 1.1)
                else:
                    combined[r["id"]]["_score"] = score
            else:
                r["_score"] = score
                combined[r["id"]] = r

        best_per_file = {}
        for r in combined.values():
            meta = r.get("metadata") or {}
            file_path = meta.get("file_path")
            if not file_path:
                continue

            file_path = identity(file_path)
            current_score = r["_score"]
            best = best_per_file.get(file_path, {}).get("_score")
            if best is None or (current_score is not None and current_score > best):
                best_per_file[file_path] = r

        sorted_results = sorted(
            best_per_file.values(), key=lambda x: x["_score"] if x["_score"] is not None else -1, reverse=True
        )
        top_results = sorted_results[:limit]

        final_results = []
        for r in top_results:
            meta = r.get("metadata") or {}
            file_path = meta.get("file_path", "")
            filename = meta.get("filename", Path(file_path).name)
            file_type = meta.get("file_type", Path(file_path).suffix)
            modified_time = meta.get("modified_time", 0.0)
            document = r.get("document", "")

            start_char = meta.get("start_char")
            snippet = self._extract_snippet(document, query)

            final_results.append(
                SearchResult(
                    file_path=file_path,
                    filename=filename,
                    folder=str(Path(file_path).parent),
                    file_type=file_type,
                    snippet=snippet,
                    score=r["_score"],
                    modified_time=float(modified_time),
                    match_start=start_char,
                    passage=document[:100],
                )
            )

        return final_results

    @staticmethod
    def _extract_snippet(
        document: str,
        query: str,
        max_length: int = 200,
        file_path: str | None = None,
        start_char: int | None = None,
        end_char: int | None = None,
    ) -> str:
        snippet_text = document

        # Clean up whitespace
        snippet_text = re.sub(r"\s+", " ", snippet_text).strip()
        if not snippet_text:
            return ""

        words = query.split()
        doc_lower = snippet_text.lower()

        for word in sorted(words, key=len, reverse=True):
            idx = doc_lower.find(word.lower())
            if idx != -1:
                start = max(0, idx - (max_length // 2))
                end = min(len(snippet_text), start + max_length)

                snippet = snippet_text[start:end].strip()
                if start > 0:
                    snippet = "..." + snippet
                if end < len(snippet_text):
                    snippet = snippet + "..."
                return snippet

        if len(snippet_text) > max_length:
            return snippet_text[:max_length] + "..."
        return snippet_text
