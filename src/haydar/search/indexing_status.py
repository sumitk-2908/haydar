"""Interface layer for indexing status consumed by the UI.

The architecture rule in ``.agents/AGENTS.md`` is that ``src/haydar/ui/`` may
import only from ``search/`` or ``config.py``, never from ``indexer/`` internals.
The UI still needs to *render* index state, so the read-only view types are
re-exported here and the widgets depend on this module instead.

Only value types and enums cross this boundary. The engine, coordinator, and
cache stay behind it, so the backend remains replaceable without touching Qt.
"""

from __future__ import annotations

from dataclasses import dataclass

from haydar.indexer.engine import (
    IndexSnapshot,
    JobKind,
    JobOutcome,
    JobPhase,
)

__all__ = [
    "IndexSnapshot",
    "IndexSummary",
    "JobKind",
    "JobOutcome",
    "JobPhase",
    "deferred_message",
    "describe",
    "get_index_summary",
]


@dataclass(frozen=True)
class IndexSummary:
    """Lightweight read-only index summary safe to consume from ``ui/``."""

    indexed_file_count: int = 0
    is_indexing: bool = False


def get_index_summary(*, is_indexing: bool = False) -> IndexSummary:
    """Return the cached indexed file count without exposing ``indexer/`` to UI."""
    import sqlite3

    from haydar.search.generations import active_dir

    db_path = active_dir() / "haydar_cache.db"
    if not db_path.is_file():
        return IndexSummary(indexed_file_count=0, is_indexing=is_indexing)
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM file_cache WHERE disposition='indexed' AND chunk_count>0"
            ).fetchone()
            count = int(row[0]) if row else 0
        finally:
            conn.close()
    except Exception:
        count = 0
    return IndexSummary(indexed_file_count=count, is_indexing=is_indexing)


# User-facing copy for each state. Kept here rather than in the widget so the
# CLI and the GUI describe the same state identically.
_MESSAGES = {
    "running": "Indexing in background. Search includes committed files.",
    "pausing": "Pausing after current batch…",
    "paused": "Indexing paused. Indexed files remain searchable.",
    "cancelled": "Initial indexing cancelled. Search covers indexed files only.",
    "failed": "Indexing stopped. Search covers indexed files only.",
    "resumed": "Resuming indexing. Already indexed files were kept.",
    "complete": "All configured folders indexed.",
    "ocr_backfill": "Adding image text to search…",
}


def describe(snapshot: IndexSnapshot, *, resumed: bool = False) -> str:
    """Return the status message for a snapshot, including honest counts.

    During discovery the message carries a discovered count rather than a
    percentage, because the denominator is still moving.
    """
    if snapshot.outcome is JobOutcome.COMPLETE:
        return _MESSAGES["complete"]
    if snapshot.outcome is JobOutcome.CANCELLED:
        return _MESSAGES["cancelled"]
    if snapshot.outcome is JobOutcome.FAILED:
        reason = snapshot.error_message.strip()
        base = _MESSAGES["failed"]
        return f"{base} {reason[:120]}" if reason else base
    if snapshot.outcome is JobOutcome.PAUSED:
        return _MESSAGES["paused"]

    if snapshot.phase is JobPhase.PAUSING:
        return _MESSAGES["pausing"]
    if snapshot.phase is JobPhase.CANCELLING:
        return "Cancelling after current batch…"

    if snapshot.kind is JobKind.OCR_BACKFILL:
        return f"{_MESSAGES['ocr_backfill']} {snapshot.committed_files} image(s) added."

    base = _MESSAGES["resumed"] if resumed else _MESSAGES["running"]
    if not snapshot.discovery_complete:
        return f"{base} Found {snapshot.discovered} file(s) so far."
    done = snapshot.examined + snapshot.skipped_unchanged
    total = snapshot.discovered + snapshot.skipped_unchanged
    return f"{base} {done} of {total} file(s)."


def deferred_message(count: int) -> str:
    """Return the OCR-deferred notice for ``count`` images."""
    return f"{count} image{'s' if count != 1 else ''} are waiting for OCR."


def health_details(config) -> str:
    """Read only aggregate counters and the saved roots, without loading a model."""
    import sqlite3
    from contextlib import closing
    from datetime import datetime

    from haydar.search.generations import RepairRequired, active_dir, status

    lines = [status(config)]
    try:
        path = active_dir() / "haydar_cache.db"
        if path.is_file():
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
                indexed, empty, deferred = db.execute(
                    "SELECT count(*) FILTER (WHERE disposition='indexed' AND chunk_count>0), "
                    "count(*) FILTER (WHERE disposition='empty' OR (disposition='indexed' AND chunk_count=0)), "
                    "count(*) FILTER (WHERE disposition='ocr_deferred') FROM file_cache"
                ).fetchone()
                lines.append(f"{indexed} searchable, {empty} empty, {deferred} waiting for OCR")
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='coverage'").fetchone():
                    row = db.execute("SELECT * FROM omissions").fetchone()
                    if row:
                        lines.append(f"Last scan skipped {row[0]} oversized, {row[1]} unsupported, "
                                     f"{row[2]} excluded files and had {row[3]} read errors.")
                    for root in config.roots():
                        row = db.execute("SELECT scanned, incomplete FROM coverage WHERE root=?", (root,)).fetchone()
                        when = datetime.fromtimestamp(row[0]).strftime("%Y-%m-%d %H:%M") if row and row[0] else "never"
                        warning = " (unavailable or incomplete)" if row and row[1] else ""
                        lines.append(f"{root} - last scanned {when}{warning}")
                    return "\n".join(lines)
    except (sqlite3.Error, OSError, ValueError, OverflowError, RepairRequired):
        lines.append("Scan details unavailable. Retry or repair the index.")
    lines.extend(f"{root} - no scan recorded" for root in config.roots())
    return "\n".join(lines)
