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
    for tail in ("alpha", "bravo"):
        (child / f"{tail}.txt").write_text("x" * 8192 + tail)
    config = HaydarConfig(excluded_patterns=[], folders=list(map(str, (a, child, b))))
    search = HybridSearch(config, store=persistent_store)
    with IndexingEngine(config, store=persistent_store) as engine:
        assert engine.run_job().outcome == JobOutcome.COMPLETE
        assert len(engine.cache.get_all_filepaths()) == 3
        results = {r.filename: r.snippet for r in search.search("marker")}
        assert "table marker" in results["sample.docx"]
        for tail in ("alpha", "bravo"):
            snippets = {r.filename: r.snippet for r in search.search(tail)}
            assert tail in snippets[f"{tail}.txt"]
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
