"""Behavioral gates for the retrieval and resource budgets."""

import multiprocessing
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock

import pytest
from pypdf import PdfWriter

from haydar.config import HaydarConfig
from haydar.indexer import extractors
from haydar.indexer.cache import CacheEntry
from haydar.indexer.engine import IndexingEngine, JobOutcome, _Batch
from haydar.indexer.supervisor import supervise
from haydar.search.hybrid import HybridSearch
from haydar.search.store import VectorStore


@pytest.mark.parametrize(
    "text", ["val[i]+=n*2;" * 3000, "é" * 33000, "one two three tail"],
    ids=["dense-code", "unbroken-unicode", "short-tail"],
)
def test_token_windows_have_no_gaps_or_truncated_tail(text):
    def offsets(value):
        return [(i, i + 1) for i in range(len(value))]

    chunks = IndexingEngine._chunk_text(text, 160, 24, offsets)
    end = 0
    for chunk in chunks:
        assert chunk["start_char"] <= end
        end = chunk["end_char"]
        assert text[chunk["start_char"] : end] == chunk["text"]
        assert len(offsets(chunk["text"])) <= 160
    assert end == len(text)


def test_cache_rows_alone_flush():
    batch = _Batch(HaydarConfig())
    pages = []
    for i in range(600):
        batch.add_cache_only(
            CacheEntry(str(i), 1, 0, None, 0, "empty" if i % 2 else "ocr_deferred")
        )
        if batch.should_flush():
            pages.append(len(batch.take().cache_entries))
    assert pages == [256, 256]
    assert len(batch.cache_entries) == 88


def test_large_file_failure_has_no_commit_marker(tmp_path, tmp_haydar):
    root = tmp_path / "data"
    root.mkdir()
    path = root / "many.txt"
    path.write_text("word " * 19)
    config = HaydarConfig(
        folders=[str(root)],
        excluded_patterns=[],
        chunk_size=4,
        chunk_overlap=1,
        embedding_batch_size=2,
    )
    store = MagicMock()
    store.add_documents.side_effect = [None, RuntimeError("write fault")]
    with IndexingEngine(config, store=store) as engine:
        assert engine.run_job().outcome == JobOutcome.FAILED
        assert not engine.cache.get(str(path))
        assert (tmp_haydar / "db" / "pending.json").exists()
        store.add_documents.side_effect = None
        assert engine.run_job().outcome == JobOutcome.COMPLETE
        assert engine.cache.get(str(path))["chunk_count"] == 6
        assert all(
            len(call.kwargs["ids"]) <= 2 for call in store.add_documents.call_args_list
        )


def test_crowding_refills_and_unknown_is_last(tmp_path, tmp_haydar):
    paths = [tmp_path / "a.txt", tmp_path / "b.txt"]
    for p in paths:
        p.touch()
    rows = [
        dict(
            id=str(i),
            metadata={"file_path": str(paths[i == 6])},
            distance=None if i == 6 else 0.8,
        )
        for i in range(7)
    ]
    store = MagicMock()
    store.query.side_effect = lambda query, n_results: rows[:n_results]
    search = HybridSearch(
        HaydarConfig(folders=[str(tmp_path)], excluded_patterns=[]), store=store
    )
    hits = search.search("term", limit=2)
    assert [hit.filename for hit in hits] == ["a.txt", "b.txt"]
    assert hits[-1].score is None
    assert [call.kwargs["n_results"] for call in store.query.call_args_list] == [6, 12]


def test_backend_caps_and_metadata_pages():
    store = VectorStore.__new__(VectorStore)
    store.client = MagicMock()
    store.client.get_max_batch_size.return_value = 2
    store._embed_lock = MagicMock()
    store.collection = MagicMock()
    store.add_documents(list("abcde"), list("ABCDE"), [{}] * 5)
    assert [len(c.kwargs["ids"]) for c in store.collection.upsert.call_args_list] == [
        2,
        2,
        1,
    ]
    store.collection.get.side_effect = [
        {"metadatas": [{"file_path": "a"}] * 256},
        {"metadatas": [{"file_path": "b"}]},
    ]
    assert store.get_all_file_paths() == {"a", "b"}
    assert [c.kwargs["offset"] for c in store.collection.get.call_args_list] == [0, 256]


def test_parser_timeout_reaps_worker():
    before = multiprocessing.active_children()
    start = time.monotonic()
    with pytest.raises(TimeoutError):
        supervise(time.sleep, 30, timeout=0.15)
    assert time.monotonic() - start < 5
    assert multiprocessing.active_children() == before


def test_search_runs_between_inference_slices(tmp_path):
    store = VectorStore.__new__(VectorStore)
    store.root = tmp_path
    store.client = MagicMock()
    store.client.get_max_batch_size.return_value = 4096
    store.collection = MagicMock()
    store._query_gate = threading.Lock()
    order = []
    started = threading.Event()

    def upsert(**kwargs):
        order.append(len(kwargs["ids"]))
        if len(order) == 1:
            started.set()
            deadline = time.monotonic() + 3
            while not store._query_gate.locked() and time.monotonic() < deadline:
                time.sleep(0.001)

    store.collection.upsert.side_effect = upsert
    store.collection.query.side_effect = lambda **kwargs: order.append("query") or {}
    with ThreadPoolExecutor(1) as pool:
        write = pool.submit(store.add_documents, ["id"] * 20, ["text"] * 20, [{}] * 20)
        assert started.wait(3)
        store.query("search")
        write.result(timeout=3)
    assert order == [16, "query", 4]


def test_protected_malformed_and_oversized_documents(tmp_path, monkeypatch):
    path = tmp_path / "sample.pdf"
    path.write_bytes(b"bad pdf")
    assert (
        extractors.extract(path).disposition == extractors.Disposition.PERMANENT_ERROR
    )
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.encrypt("test-password")
    writer.write(path)
    assert (
        extractors.extract(path).disposition == extractors.Disposition.PERMANENT_ERROR
    )
    text = tmp_path / "sample.txt"
    text.write_text("x" * 20)
    monkeypatch.setattr(extractors, "MAX_TEXT", 10)
    assert extractors.extract(text).disposition == extractors.Disposition.TOO_LARGE


def test_factory_preset_migrates_without_overwriting_custom_settings():
    assert (
        HaydarConfig.from_raw(dict(chunk_size=500, chunk_overlap=50)).chunk_size == 224
    )
    assert (
        HaydarConfig.from_raw(dict(chunk_size=400, chunk_overlap=20)).chunk_size == 400
    )


def test_unpublished_index_requires_matching_token_policy(tmp_haydar):
    from haydar.search.generations import RepairRequired, guard_initial

    config = HaydarConfig()
    store = MagicMock(
        root=tmp_haydar / "db", revision="snapshot", tokenizer="test", content_limit=254
    )
    store.collection.count.return_value = 0
    guard_initial(config, store)
    store.collection.count.return_value = 20
    guard_initial(config, store)
    config.chunk_size = 160
    with pytest.raises(RepairRequired):
        guard_initial(config, store)


def test_model_limit_caps_requested_size_and_keeps_tail(tmp_haydar, tmp_path):
    path = tmp_path / "test.py"
    path.write_text("f(x);" * 40 + "return")
    store = MagicMock(content_limit=17)
    store.offsets.side_effect = lambda text: [(i, i + 1) for i in range(len(text))]
    config = HaydarConfig(folders=[str(tmp_path)], excluded_patterns=[])
    with IndexingEngine(config, store=store) as engine:
        assert engine.run_job().outcome == JobOutcome.COMPLETE
    documents = [
        doc
        for call in store.add_documents.call_args_list
        for doc in call.kwargs["documents"]
    ]
    assert max(map(len, documents)) == 17
    assert documents[-1].endswith("return")


def test_page_and_pixel_limits_precede_expensive_work(tmp_path, monkeypatch):
    from PIL import Image

    from haydar.ocr import TesseractInfo, TesseractStatus

    reader = MagicMock(is_encrypted=False)
    page = MagicMock()
    reader.pages = [page] * (extractors.MAX_PAGES + 1)
    monkeypatch.setattr(extractors.pypdf, "PdfReader", lambda path: reader)
    assert extractors._extract_pdf(tmp_path / "long.pdf") is None
    page.extract_text.assert_not_called()

    path = tmp_path / "sign.png"
    Image.new("RGB", (8, 8)).save(path)
    monkeypatch.setattr(extractors, "MAX_PIXELS", 63)
    monkeypatch.setattr(
        extractors,
        "detect_tesseract",
        lambda: TesseractInfo(TesseractStatus.FOUND, "test", "unused"),
    )
    ocr = MagicMock()
    monkeypatch.setitem(__import__("sys").modules, "pytesseract", ocr)
    assert (
        extractors._extract_image(path).disposition == extractors.Disposition.TOO_LARGE
    )
    ocr.image_to_string.assert_not_called()
