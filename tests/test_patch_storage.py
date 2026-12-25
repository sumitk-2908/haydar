"""Offline persistence tests for extraction and scope changes."""

from pathlib import Path

import pytest
from docx import Document

from haydar.config import HaydarConfig
from haydar.indexer.engine import IndexingEngine, JobOutcome
from haydar.search.hybrid import HybridSearch
from haydar.search.store import VectorStore


@pytest.fixture
def persistent_store(tmp_haydar, monkeypatch):
    from chromadb.api.types import EmbeddingFunction

    class Fixed(EmbeddingFunction):
        def __init__(self):
            pass

        def get_config(self):
            return {}

        @staticmethod
        def build_from_config(config):
            return Fixed()

        @staticmethod
        def name():
            return "offline-test"

        def __call__(self, input):
            return [[1.0, 0.0] for _ in input]

    monkeypatch.setattr(
        "haydar.search.store.SentenceTransformerEmbeddingFunction", lambda **kw: Fixed()
    )
    offline = tmp_haydar / "models" / "models--sentence-transformers--all-MiniLM-L6-v2" / "snapshots" / "fixed"
    monkeypatch.setattr("haydar.search.store.local_snapshot", lambda *a: offline)
    monkeypatch.setattr("haydar.setup._default_model_prefetcher", lambda *a: None)
    offline.mkdir(parents=True)
    (offline / "config.json").write_text("{}")
    store = VectorStore(HaydarConfig(folders=[]))
    yield store
    if hasattr(store.client, "close"):
        store.client.close()


def test_persistent_scope_and_text(tmp_path, persistent_store):
    a, b = tmp_path / "docs", tmp_path / "docs-more"
    a.mkdir()
    child = b / "nested"
    child.mkdir(parents=True)
    doc = Document()
    doc.add_paragraph("Readable résumé")
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "table marker"
    doc.save(str(a / "sample.docx"))
    # Keep search terms out of filenames so we exercise content snippets.
    tails = {"first.txt": "alpha", "second.txt": "bravo"}
    for filename, tail in tails.items():
        (child / filename).write_text("x" * 8192 + tail)
    config = HaydarConfig(excluded_patterns=[], folders=list(map(str, (a, child, b))))
    search = HybridSearch(config, store=persistent_store)
    with IndexingEngine(config, store=persistent_store) as engine:
        assert engine.run_job().outcome == JobOutcome.COMPLETE
        assert len(engine.cache.get_all_filepaths()) == 3
        results = {r.filename: r.snippet for r in search.search("marker")}
        assert "table marker" in results["sample.docx"]
        for filename, tail in tails.items():
            snippets = {r.filename: r.snippet for r in search.search(tail)}
            assert tail in snippets[filename]
        config.folders = [str(b)]
        assert all(Path(r.file_path).is_relative_to(b) for r in search.search("marker"))
        for force in (False, True):
            assert engine.run_job(force=force).outcome == JobOutcome.COMPLETE
            assert len(persistent_store.get_all_file_paths()) == 2
        config.folders = []
        assert engine.run_job().outcome == JobOutcome.COMPLETE
        assert not persistent_store.get_all_file_paths()
        assert not engine.cache.get_all_filepaths()
        assert (a / "sample.docx").exists()


def test_legacy_retry_and_shared_text(
    tmp_path, tmp_haydar, persistent_store, monkeypatch
):
    from haydar.indexer.engine import maintenance_due
    from haydar.indexer.extractors import Disposition, ExtractionOutcome

    files = [tmp_path / name for name in ("one.txt", "two.txt")]
    config = HaydarConfig(folders=[str(tmp_path)], excluded_patterns=[])
    legacy = "a" * 32
    old = tmp_haydar / "cache" / f"{legacy}.txt"
    old.write_text("incorrect")
    with IndexingEngine(config, store=persistent_store) as engine:
        for path in files:
            path.write_text("same")
            engine.cache.set(str(path), path.stat().st_mtime, 4, legacy, 1)
        with monkeypatch.context() as m:
            m.setattr(
                "haydar.indexer.engine.extract",
                lambda *a, **kw: ExtractionOutcome(Disposition.TRANSIENT_ERROR),
            )
            assert engine.run_job().errors == 2
        assert maintenance_due(config)
        assert not old.exists()
    with IndexingEngine(config, store=persistent_store) as engine:
        assert engine.run_job().committed_files == 2
        assert not maintenance_due(config)
        key = engine.cache.get(str(files[0]))["file_hash"]
        cache = tmp_haydar / "cache" / f"{key}.txt"
        assert cache.exists()
        engine.cache.remove(str(files[0]))  # Simulate an orphan in Chroma.
        config.excluded_patterns.append("ONE.txt")
        assert engine.run_job().outcome == JobOutcome.COMPLETE
        assert persistent_store.get_all_file_paths() == {str(files[1])}
        assert cache.exists()
        config.excluded_patterns.append("*.txt")
        assert engine.run_job().outcome == JobOutcome.COMPLETE
        assert not cache.exists() and not persistent_store.get_all_file_paths()
        assert all(path.read_text() == "same" for path in files)


def test_verification_and_edit_during_read(tmp_path, tmp_haydar, monkeypatch):
    import os
    from unittest.mock import MagicMock

    from haydar.indexer.extractors import extract

    path = tmp_path / "source.txt"
    path.write_text("before")
    config = HaydarConfig(folders=[str(tmp_path)], excluded_patterns=[])
    store = MagicMock()
    with IndexingEngine(config, store=store) as engine:
        assert engine.run_job().committed_files == 1
        key = engine._compute_hash(path)
        cache = tmp_haydar / "cache" / f"{key}.txt"
        cache.write_bytes(cache.read_bytes()[:-1])
        assert extract(path, file_hash=key).text == "before"
        stamp = path.stat().st_mtime_ns
        path.write_text("edited")
        os.utime(path, ns=(stamp, stamp))
        assert engine.run_job().skipped_unchanged == 1
        assert engine.run_job(force=True).committed_files == 1
        assert store.add_documents.call_args.kwargs["documents"] == ["edited"]

        def racing_read(*args, **kwargs):
            result = extract(*args, **kwargs)
            if result.text == "edited":
                path.write_text("new content")
            return result

        monkeypatch.setattr("haydar.indexer.engine.extract", racing_read)
        assert engine.run_job(force=True).committed_files == 1
        assert store.add_documents.call_args.kwargs["documents"] == ["new content"]


def test_renamed_and_case_only_paths(tmp_path, persistent_store):
    folder = tmp_path / "files"
    folder.mkdir()
    path = folder / "Report.txt"
    path.write_text("quarterly")
    config = HaydarConfig(folders=[str(folder), str(folder).upper()], excluded_patterns=[])
    assert config.roots() == [str(folder)]
    with IndexingEngine(config, store=persistent_store) as engine:
        for name in ("Report.txt", "report.txt", "summary.txt"):
            if name != path.name:
                path = path.rename(folder / name)
            assert engine.run_job().outcome == JobOutcome.COMPLETE
            assert persistent_store.get_all_file_paths() == {str(path)}
            assert engine.cache.get_all_filepaths() == {str(path)}


def test_generations_activate_rollback_and_repair(tmp_path, tmp_haydar, persistent_store, monkeypatch):
    from haydar.indexer.cache import FileCache
    from haydar.search import generations as gen

    root = tmp_path / "documents"
    root.mkdir()
    source = root / "source.txt"
    source.write_text("first generation")
    cfg = HaydarConfig(folders=[str(root)], excluded_patterns=[], schema_version=0,
                       search_ready=True, unknown_keys={"extension": 4})
    cfg.save()
    gen.rebuild(cfg)
    first = gen.active_dir()
    assert first != tmp_haydar / "db"
    assert gen.problem(HaydarConfig.load()) == ""
    assert HaydarConfig.load().unknown_keys == {"extension": 4}
    assert gen.manifest()["dimension"] == 2
    assert gen.manifest()["chunk_policy"] == "token-offsets-v2"
    source.write_text("second generation")
    cfg.chunk_overlap = 13
    cfg.embedding_model = "other-model"
    cfg.save()
    assert "Rebuild" in gen.status(cfg)
    assert gen.active_config(cfg).chunk_overlap == 34
    original = gen._atomic

    def fail_switch(path, data):
        if path.name == "active.json":
            raise OSError("activation failed")
        original(path, data)

    with monkeypatch.context() as m:
        m.setattr(gen, "_atomic", fail_switch)
        with pytest.raises(OSError, match="activation failed"):
            gen.rebuild(cfg)
    assert gen.active_dir() == first
    gen.rebuild(cfg)
    assert gen.active_dir() != first
    assert gen.manifest()["embedding_model"] == "other-model"
    assert gen.manifest()["chunk_overlap"] == 13
    cache = FileCache()
    assert cache.db_path.parent == gen.active_dir()
    cache.close()
    cfg.folders = []
    cfg.save()
    gen.rollback(cfg)
    assert gen.active_dir() == first
    assert not HaydarConfig.load().folders
    assert source.read_text() == "second generation"
    gen.cleanup()
    assert first.exists()


def test_interrupted_write_requires_repair(tmp_path, tmp_haydar, persistent_store, monkeypatch):
    from haydar.indexer.cache import CacheWriteError
    from haydar.search import generations as gen

    root = tmp_path / "files"
    root.mkdir()
    doc = root / "a.txt"
    doc.write_text("before")
    config = HaydarConfig(folders=[str(root)], excluded_patterns=[], search_ready=True,
                          initial_index_state="complete")
    config.save()
    with IndexingEngine(config, store=persistent_store) as engine:
        assert engine.run_job().outcome == JobOutcome.COMPLETE
        doc.write_text("after")
        def interrupt(*args, **kwargs):
            raise CacheWriteError("disk full")
        monkeypatch.setattr(engine.cache, "set_many", interrupt)
        assert engine.run_job().outcome == JobOutcome.FAILED
    from haydar.search.store import VectorStoreError

    for query in (persistent_store.query, persistent_store.query_with_filter):
        with pytest.raises(VectorStoreError, match="interrupted"):
            query("after")
    for _ in range(2):
        assert "interrupted" in gen.problem(HaydarConfig.load())
    gen.rebuild(config)
    assert not gen.problem(HaydarConfig.load())
    assert doc.read_bytes() == b"after"


def test_authoritative_scan_keeps_offline_root(tmp_path, persistent_store, monkeypatch):
    from haydar.indexer.engine import JobKind

    roots = [tmp_path / name for name in ("one", "two")]
    for root in roots:
        root.mkdir()
        (root / "file.txt").write_text(root.name)
    config = HaydarConfig(folders=list(map(str, roots)), excluded_patterns=[])
    with IndexingEngine(config, store=persistent_store) as engine:
        engine.run_job()
        def denied(folder, onerror):
            onerror(PermissionError(13, "Access denied", str(folder)))
            return iter(())

        with monkeypatch.context() as m:
            m.setattr("haydar.indexer.engine.os.walk", denied)
            incomplete = engine.run_job(kind=JobKind.INCREMENTAL, authoritative=True)
            assert incomplete.unavailable_roots == tuple(map(str, roots))
            assert incomplete.deleted == 0
        offline = roots[0].rename(tmp_path / "offline")
        (roots[1] / "file.txt").unlink()
        result = engine.run_job(kind=JobKind.INCREMENTAL, authoritative=True)
        assert result.outcome == JobOutcome.FAILED
        assert result.unavailable_roots == (str(roots[0]),)
        assert persistent_store.get_all_file_paths() == {str(roots[0] / "file.txt")}
        offline.rename(roots[0])
        (roots[0] / "file.txt").unlink()
        assert engine.run_job(kind=JobKind.INCREMENTAL, authoritative=True).deleted == 1
        assert not persistent_store.get_all_file_paths()


@pytest.mark.parametrize("boundary", ["delete", "upsert", "cache", "before_switch", "after_switch"])
@pytest.mark.slow
def test_process_loss_at_write_boundary(tmp_haydar, tmp_path, boundary):
    """Kill an isolated writer without unwinding contexts, then open twice."""
    import os
    import subprocess
    import sys

    folder = tmp_path / "docs"
    folder.mkdir()
    source = folder / "report.txt"
    original = b"synthetic document"
    source.write_bytes(original)
    config = HaydarConfig(folders=[str(folder)], excluded_patterns=[], search_ready=True)
    config.save()
    child = r"""
import os, sys
from chromadb.api.types import EmbeddingFunction
from haydar.config import HaydarConfig
from haydar.search import generations as gen, store
from haydar.indexer.cache import FileCache
from haydar.indexer.engine import IndexingEngine

class Fixed(EmbeddingFunction):
    def __init__(self):
        pass
    def get_config(self):
        return {}
    @staticmethod
    def build_from_config(config):
        return Fixed()
    @staticmethod
    def name():
        return "crash-probe"
    def __call__(self, input):
        return [[0.0, 1.0] for _ in input]

store.SentenceTransformerEmbeddingFunction = lambda **kw: Fixed()
import haydar.setup
haydar.setup._default_model_prefetcher = lambda *a: None
store.local_snapshot = lambda *a: store.MODELS_DIR
cfg = HaydarConfig.load()
gen.rebuild(cfg)
boundary = sys.argv[1]
if boundary.endswith("switch"):
    publish = gen._atomic
    def interrupt(path, data):
        if path.name == "active.json" and boundary == "before_switch":
            os._exit(72)
        publish(path, data)
        if path.name == "active.json":
            os._exit(72)
    gen._atomic = interrupt
    gen.rebuild(cfg)
else:
    cls, method = {"delete": (store.VectorStore, "delete_by_filepaths"),
                   "upsert": (store.VectorStore, "add_documents"),
                   "cache": (FileCache, "set_many")}[boundary]
    original = getattr(cls, method)
    def interrupt(*args, **kwargs):
        original(*args, **kwargs)
        os._exit(72)
    setattr(cls, method, interrupt)
    with IndexingEngine(cfg, allow_download=True) as engine:
        engine.run_job(force=True)
"""
    env = dict(os.environ, HAYDAR_HOME=str(tmp_haydar), PYTHONPATH=str(Path("src").resolve()))
    result = subprocess.run(
        [sys.executable, "-c", child, boundary], env=env, timeout=60, capture_output=True,
    )
    assert result.returncode == 72, result.stderr
    restart = """
import sys
from haydar.config import HaydarConfig
from haydar.search import generations as gen

reason = gen.problem(HaydarConfig.load())
if sys.argv[1].endswith("switch"):
    assert not reason, reason
    assert gen.manifest()["dimension"] == 2
else:
    assert "interrupted" in reason, reason
"""
    for _ in range(2):
        result = subprocess.run(
            [sys.executable, "-c", restart, boundary], env=env, timeout=20, capture_output=True,
        )
        assert result.returncode == 0, result.stderr
        assert source.read_bytes() == original


def test_disk_full_and_missing_collection(tmp_path, persistent_store, monkeypatch):
    from types import SimpleNamespace

    from haydar.search import generations as gen

    config = HaydarConfig(folders=[], search_ready=True)
    config.save()
    gen.rebuild(config)
    active = gen.active_dir()
    with monkeypatch.context() as m:
        m.setattr(gen.shutil, "disk_usage", lambda path: SimpleNamespace(free=0))
        with pytest.raises(gen.RepairRequired, match="space"):
            gen.rebuild(config)
    assert gen.active_dir() == active
    (active / "chroma.sqlite3").rename(active / "missing.sqlite3")
    assert gen.problem(config)
    gen.rebuild(config)
    assert not gen.problem(HaydarConfig.load())


def test_sqlite_operational_error_does_not_quarantine(tmp_haydar, monkeypatch):
    import sqlite3

    from haydar.indexer.cache import CacheWriteError, FileCache

    cache = FileCache()
    cache.close()
    original = cache.db_path.read_bytes()
    def locked(self):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(FileCache, "_create_schema", locked)
    with pytest.raises(CacheWriteError, match="locked"):
        FileCache()
    assert cache.db_path.read_bytes() == original
    assert not list(cache.db_path.parent.glob("*.corrupt-*"))


def test_repair_damaged_manifest_preserves_future_format(persistent_store):
    from haydar.search import generations as gen

    cfg = HaydarConfig(folders=[], search_ready=True)
    cfg.save()
    path = gen.cfg.DB_DIR / "active.json"
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_bytes(b"{")
    assert gen.problem(cfg)
    gen.rebuild(cfg)
    assert not gen.problem(cfg)
    assert next(path.parent.glob("active.corrupt-*")).read_bytes() == b"{"
    future = b'{"schema":9999}'
    path.write_bytes(future)
    with pytest.raises(gen.RepairRequired):
        gen.rebuild(cfg)
    assert path.read_bytes() == future
