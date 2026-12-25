"""Local index generations. Only the manifest selects a published database."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import time
import uuid
from collections import Counter
from contextlib import closing, contextmanager
from contextvars import ContextVar
from copy import copy
from pathlib import Path

from haydar import config as cfg
from haydar.ownership import profile_writer

_build: ContextVar[Path | None] = ContextVar("build", default=None)
RETENTION = 7 * 86400
_writing: set[Path] = set()


class RepairRequired(RuntimeError):
    pass


class DamagedManifest(RepairRequired):
    """Unreadable JSON can be quarantined during explicit repair."""


def _atomic(path: Path, data: dict):
    temp = path.with_name(path.name + "." + uuid.uuid4().hex)
    try:
        with temp.open("x", encoding="utf-8") as stream:
            json.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _directory(name: str) -> Path:
    if name == "legacy":
        return cfg.DB_DIR
    if not isinstance(name, str) or not re.fullmatch("[0-9a-f]{32}", name):
        raise RepairRequired("Invalid index generation.")
    path = cfg.DB_DIR / "generations" / name
    if path.resolve() != cfg.DB_DIR.resolve() / "generations" / name:
        raise RepairRequired("Unsafe index generation path.")
    return path


def manifest() -> dict:
    if _build.get():
        return {}
    try:
        data = json.loads((cfg.DB_DIR / "active.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise DamagedManifest("Invalid index manifest.") from exc
    if not isinstance(data, dict) or data.get("schema") != cfg.CURRENT_SCHEMA_VERSION:
        raise RepairRequired("Unsupported index manifest. Check your Haydar version.")
    _directory(data.get("generation"))
    if not all(
        data.get(key)
        for key in ("embedding_model", "revision", "tokenizer", "dimension")
    ):
        raise RepairRequired("Incomplete model information in the index manifest.")
    if (
        data.get("metric") != "cosine"
        or data.get("chunk_policy") not in ("word-spans-v1", "token-offsets-v2")
        or data.get("extraction") != "extract-v2"
    ):
        raise RepairRequired("Unsupported index policy. Check your Haydar version.")
    size, overlap = data.get("chunk_size"), data.get("chunk_overlap")
    if (
        type(size) is not int
        or type(overlap) is not int
        or not 0 <= overlap < size <= 2000
    ):
        raise RepairRequired("Invalid index chunk settings.")
    return data


def building() -> bool:
    return _build.get() is not None


def active_dir() -> Path:
    return _build.get() or _directory(manifest().get("generation", "legacy"))


def active_config(config):
    """Always take scope from the user's latest settings, even after rollback."""
    data = manifest()
    if not data:
        return config
    active = copy(config)
    for key in ("embedding_model", "chunk_size", "chunk_overlap"):
        setattr(active, key, data[key])
    return active


def _counts(root, *, paths=True):
    path = root / "haydar_cache.db"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise RepairRequired("The file cache failed its integrity check.")
        if paths:
            return dict(
                db.execute(
                    "SELECT filepath, chunk_count FROM file_cache WHERE chunk_count > 0"
                )
            )
        db.execute("SELECT filepath, chunk_count FROM file_cache LIMIT 1")


def interrupted(root):
    return (root / "pending.json").exists() and root not in _writing


def _check(root):
    if interrupted(root):
        raise RepairRequired("An index write was interrupted. Repair the index.")
    _counts(root, paths=False)
    path = root / "chroma.sqlite3"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute(
            "SELECT id FROM collections WHERE name=?", ("haydar_files",)
        ).fetchone()
        if not row:
            raise RepairRequired("The search collection is missing.")


def problem(config) -> str:
    if config.schema_version != cfg.CURRENT_SCHEMA_VERSION:
        return "The saved index needs a schema upgrade."
    try:
        root = active_dir()
        if interrupted(root):
            return "An index write was interrupted."
        if manifest():
            _check(root)
        elif config.search_ready and config.initial_index_state == "complete":
            return "This index has no verified model or chunk information."
        elif config.search_ready and (root / "haydar_cache.db").exists():
            _check(root)
            if not (root / "initial-policy.json").exists():
                return "This partial index has no verified chunk policy."
    except (OSError, sqlite3.Error, RepairRequired) as exc:
        return str(exc)
    return ""


def status(config) -> str:
    issue = problem(config)
    if issue:
        return issue
    active = manifest()
    if not active:
        return "No completed index yet."
    legacy = active["chunk_policy"] == "word-spans-v1"
    units = "words" if legacy else "tokens"
    pending = legacy or any(
        active[key] != getattr(config, key)
        for key in ("embedding_model", "chunk_size", "chunk_overlap")
    )
    return (
        f"Active: {active['embedding_model']} · {active['dimension']} dimensions · "
        f"{active['chunk_size']} {units}, {active['chunk_overlap']} overlap."
        + (" Rebuild to apply saved settings." if pending else "")
    )


@contextmanager
def journal(root: Path, paths):
    """A surviving intent requires a verified rebuild before serving the index."""
    if root != active_dir():
        raise RepairRequired("Index changed. Reopen the index before writing.")
    marker = root / "pending.json"
    if marker.exists():
        raise RepairRequired("Interrupted index write. Run Repair or reindex --yes.")
    _writing.add(root)
    try:
        _atomic(marker, {"paths": list(paths)})
        yield
        marker.unlink()
    finally:
        _writing.discard(root)


def _verify(store, root):
    expected = _counts(root)
    actual: Counter[str] = Counter()
    collection = store.collection
    n = collection.count()
    for offset in range(0, n, 512):
        page = collection.get(limit=512, offset=offset, include=["metadatas"])
        actual.update(item["file_path"] for item in page["metadatas"])
    if dict(actual) != expected or n != sum(expected.values()):
        raise RepairRequired("Path or chunk counts do not match the file cache.")
    store.verify_readable()
    if n and not store.query("Haydar verification", n_results=1):
        raise RepairRequired("The rebuilt index returned no test result.")


def descriptor(config, store, name):
    return dict(
        generation=name,
        schema=cfg.CURRENT_SCHEMA_VERSION,
        embedding_model=config.embedding_model,
        revision=store.revision,
        tokenizer=store.tokenizer,
        dimension=store.embed_probe(),
        metric="cosine",
        chunk_size=config.chunk_size,
        chunk_overlap=config.chunk_overlap,
        chunk_policy="token-offsets-v2",
        extraction="extract-v2",
    )


def guard_initial(config, store):
    """A resumed first crawl must use the same policy as its committed pages."""
    if building() or manifest():
        return
    path = store.root / "initial-policy.json"
    policy = dict(embedding_model=config.embedding_model, revision=store.revision,
                  tokenizer=store.tokenizer, chunk_policy="token-offsets-v2",
                  chunk_size=config.chunk_size, chunk_overlap=config.chunk_overlap,
                  content_limit=store.content_limit)
    if store.collection.count():
        if not path.exists() or json.loads(path.read_text(encoding="utf8")) != policy:
            raise RepairRequired("Unverified partial index. Choose Repair / Rebuild.")
    else:
        _atomic(path, policy)


def register_initial(config, store):
    if _build.get() or manifest() or not (cfg.DB_DIR / "chroma.sqlite3").is_file():
        return
    _verify(store, cfg.DB_DIR)
    _atomic(cfg.DB_DIR / "active.json", descriptor(config, store, "legacy"))


def _activate(config, new):
    """Manifest is authoritative. Roll back the pointer if preference saving fails."""
    with cfg._CONFIG_WRITE_LOCK:
        config.check_revision()
        _publish(config, new)


def _publish(config, new):
    path = cfg.DB_DIR / "active.json"
    damaged = None
    try:
        old = manifest()
    except DamagedManifest:
        damaged = path.with_name("active.corrupt-" + uuid.uuid4().hex)
        shutil.copyfile(path, damaged)
        old = {}
    draft = copy(config)
    draft.schema_version = cfg.CURRENT_SCHEMA_VERSION
    draft.initial_index_state = "complete"
    draft.initial_index_error = draft.initial_index_pause_reason = ""
    draft.search_ready = True
    _atomic(path, new)
    try:
        draft.save()
    except BaseException:
        if old:
            _atomic(path, old)
        elif damaged:
            os.replace(damaged, path)
        else:
            path.unlink(missing_ok=True)
        raise
    config.__dict__.update(vars(draft))


def rebuild(config, *, control=None, progress_callback=None, on_snapshot=None):
    """Build in isolation. No cache, collection or lifecycle edits on the old side."""
    from haydar.indexer.engine import IndexingEngine, JobKind, JobOutcome, _writer
    from haydar.search.store import VectorStore

    if config.schema_version not in (0, cfg.CURRENT_SCHEMA_VERSION):
        raise RepairRequired("Unsupported schema. Install a compatible Haydar version.")
    config.validate()
    with profile_writer("Haydar repair", shared=True), _writer:
        config.check_revision()
        try:
            previous = manifest()
        except DamagedManifest:
            previous = {}
        cfg.DB_DIR.mkdir(parents=True, exist_ok=True)
        # Exercise creation and atomic replacement on the manifest volume
        # before downloading a model or extracting any documents.
        probe = cfg.DB_DIR / (".probe-" + uuid.uuid4().hex)
        _atomic(probe, {})
        probe.unlink()
        old_root = _directory(previous.get("generation", "legacy"))
        size = sum(
            p.stat().st_size
            for p in old_root.rglob("*")
            if p.is_file() and "generations" not in p.relative_to(old_root).parts
        )
        if shutil.disk_usage(cfg.DB_DIR).free < max(32 << 20, size * 2):
            raise RepairRequired(
                "Insufficient free space to rebuild beside the current index."
            )
        if not config.search_ready:
            from haydar.setup import SetupCoordinator

            SetupCoordinator(config).prepare_keyword_search(None)
        name = uuid.uuid4().hex
        root = _directory(name)
        root.mkdir(parents=True)
        _atomic(root / "haydar-generation.json", {"generation": name})
        token = _build.set(root)
        try:
            with closing(VectorStore(config, allow_download=True)) as store:
                with IndexingEngine(config, store=store) as engine:
                    snapshot = engine.run_job(
                        kind=JobKind.REBUILD,
                        force=True,
                        control=control,
                        progress_callback=progress_callback,
                        on_snapshot=on_snapshot,
                    )
                if snapshot.outcome is not JobOutcome.COMPLETE:
                    raise RepairRequired(snapshot.error_message or "Rebuild stopped.")
                _verify(store, root)
                data = descriptor(config, store, name)
        finally:
            _build.reset(token)
        _check(root)
        if previous and not problem(config):
            data["fallback"] = {k: v for k, v in previous.items() if k != "fallback"}
            data["expires"] = time.time() + RETENTION
        elif previous.get("fallback"):
            data.update(fallback=previous["fallback"], expires=previous["expires"])
        if control and control.should_stop:
            raise RepairRequired("Rebuild stopped before activation.")
        _activate(config, data)
        return snapshot


def rollback(config):
    from haydar.search.store import VectorStore

    if config.schema_version != cfg.CURRENT_SCHEMA_VERSION:
        raise RepairRequired("Rollback requires a compatible index schema.")
    with profile_writer("Haydar rollback", shared=True):
        data = manifest()
        if time.time() >= data.get("expires", 0):
            raise RepairRequired("No unexpired fallback is available.")
        fallback = data["fallback"]
        root = _directory(fallback["generation"])
        _check(root)
        target = copy(config)
        for key in ("embedding_model", "chunk_size", "chunk_overlap"):
            setattr(target, key, fallback[key])
        token = _build.set(root)
        try:
            with closing(VectorStore(target, allow_download=False)) as store:
                _verify(store, root)
                verified = descriptor(target, store, fallback["generation"])
                if fallback.get("chunk_policy") == "word-spans-v1":
                    verified["chunk_policy"] = "word-spans-v1"
                if verified != fallback:
                    raise RepairRequired(
                        "The fallback model or index format has changed."
                    )
        finally:
            _build.reset(token)
        _activate(config, fallback)


def cleanup():
    """Remove only generated directories, never recurse through legacy profile data."""
    with profile_writer("Haydar cleanup", shared=True):
        data = manifest()
        if not data:
            raise RepairRequired("No active generation. Repair first.")
        if "fallback" in data:
            data.pop("fallback")
            data.pop("expires", None)
            _atomic(cfg.DB_DIR / "active.json", data)
        for path in (cfg.DB_DIR / "generations").glob("*"):
            if re.fullmatch("[0-9a-f]{32}", path.name) and path != active_dir():
                directory = _directory(path.name)
                marker = directory / "haydar-generation.json"
                if marker.is_file() and json.loads(marker.read_text()) == {
                    "generation": path.name
                }:
                    shutil.rmtree(directory)
