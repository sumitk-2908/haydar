import threading
from unittest.mock import patch

import pytest

from haydar.config import HaydarConfig, HaydarConfigError
from haydar.search.hybrid import HybridSearch, SearchError
from haydar.search.store import VectorStoreError


def test_keyword_search_without_rg_friendly_error(caplog, tmp_path):
    config = HaydarConfig(folders=[str(tmp_path)], excluded_patterns=[])
    hybrid = HybridSearch(config)

    with patch("haydar.config.get_rg_path", side_effect=HaydarConfigError("rg.exe not found")), pytest.raises(SearchError, match="rg.exe not found"):
        hybrid.search("query", mode="keyword")

    assert "rg.exe not found" in caplog.text

def test_dedup_by_file():
    config = HaydarConfig()
    hybrid = HybridSearch(config)

    semantic = [
        {"id": "chunk1", "distance": 0.2, "metadata": {"file_path": "test.txt", "start_char": 0, "end_char": 5}},
        {"id": "chunk2", "distance": 0.1, "metadata": {"file_path": "test.txt", "start_char": 10, "end_char": 15}},
    ]
    keyword = [
        {"id": "chunk1", "distance": 0.0, "metadata": {"file_path": "test.txt", "start_char": 0, "end_char": 5}}
    ]

    results = hybrid._merge_and_format(keyword_results=keyword, semantic_results=semantic, query="test", limit=10)

    # Should be deduped to 1 result per file
    assert len(results) == 1
    assert results[0].file_path == "test.txt"
    # Score is the best per-file match. chunk1: semantic distance 0.2 -> 0.8,
    # keyword-boosted x1.1 -> 0.88. chunk2: semantic distance 0.1 -> 0.9 (no keyword hit).
    # best_per_file keeps chunk2 at 0.9.
    assert results[0].score == pytest.approx(0.9)

def test_snippet_centering():
    doc = "A "*20 + "TARGET" + " B"*20
    snippet = HybridSearch._extract_snippet(doc, "TARGET", max_length=15)

    assert "TARGET" in snippet
    assert len(snippet) <= 25 # 15 + '...' padding


def test_semantic_search_surfaces_store_error(tmp_haydar, caplog, monkeypatch):
    config = HaydarConfig(folders=[str(tmp_haydar.parent)])
    hybrid = HybridSearch(config)

    monkeypatch.setattr(HybridSearch, "store", property(lambda self: (_ for _ in ()).throw(VectorStoreError("boom"))))

    with pytest.raises(SearchError, match="boom"):
        hybrid.search("query")
    assert "boom" in caplog.text


def test_stream_ripgrep_process_killed_on_cancel(tmp_haydar):
    config = HaydarConfig()
    config.folders = [str(tmp_haydar)]
    hybrid = HybridSearch(config)
    cancel_event = threading.Event()
    cancel_event.set()

    events = list(hybrid.events("query", mode="keyword", cancel_event=cancel_event))
    assert [e.status for e in events] == ["cancelled"]

    assert not hasattr(hybrid, "_rg_process")


def test_merge_and_format(tmp_haydar):
    config = HaydarConfig()
    hybrid = HybridSearch(config)

    keyword_results = [
        {"id": "doc1", "distance": 0.2, "metadata": {"file_path": "a.txt"}},
        {"id": "doc2", "distance": None, "metadata": {"file_path": "b.txt", "start_char": 0, "end_char": 5}, "document": "hello world"}
    ]
    semantic_results = [
        {"id": "doc1", "distance": 0.1, "metadata": {"file_path": "a.txt"}},
        {"id": "doc3", "distance": 0.5, "metadata": {"file_path": "c.txt"}}
    ]

    results = hybrid._merge_and_format(keyword_results, semantic_results, "hello", 10)
    assert len(results) == 3
    files = {r.file_path for r in results}
    assert files == {"a.txt", "b.txt", "c.txt"}


def test_extract_snippet(tmp_haydar):
    config = HaydarConfig()
    hybrid = HybridSearch(config)

    snippet = hybrid._extract_snippet("hello beautiful world, this is a test.", "beautiful test")
    assert "beautiful" in snippet

    # Empty doc
    assert hybrid._extract_snippet("", "query") == ""

    # Word not found
    assert "not_found" not in hybrid._extract_snippet("hello world", "not_found")


def test_merge_and_format_edge_cases():
    config = HaydarConfig()
    hybrid = HybridSearch(config)

    keyword = [{"distance": 0.5}, {"id": "x"}]
    semantic = [{"distance": None}, {"id": "y", "metadata": {"file_path": "a.txt"}}]

    results = hybrid._merge_and_format(keyword, semantic, "q", 10)
    assert len(results) == 1
    assert results[0].file_path == "a.txt"


def test_extract_snippet_uses_stored_passage(tmp_path):
    f = tmp_path / "test.txt"
    f.write_text("A" * 50 + "HELLO" + "B" * 50)
    snippet = HybridSearch._extract_snippet("ignore", "HELLO", max_length=10, file_path=str(f), start_char=50, end_char=55)
    assert snippet == "ignore"


def test_hybrid_search_empty():
    config = HaydarConfig()
    search = HybridSearch(config)
    results = search.search("")
    assert len(results) == 0


def test_keyword_search_keeps_first_match_per_path_and_limits_results(tmp_path, monkeypatch):
    import json
    from io import StringIO
    from unittest.mock import Mock

    def event(name, text):
        return json.dumps({
            "type": "match",
            "data": {"path": {"text": str(tmp_path / name)}, "lines": {"text": text}},
        })

    process = Mock(
        stderr=StringIO(),
        stdout=StringIO("\n".join([
            event("b.txt", "first hit"),
            event("b.txt", "second hit"),
            event("a.txt", "third hit"),
            event("c.txt", "fourth hit"),
        ])),
    )
    monkeypatch.setattr("haydar.config.get_rg_path", lambda: "rg.exe")
    monkeypatch.setattr("subprocess.Popen", Mock(return_value=process))
    for name in ("a.txt", "b.txt", "c.txt"):
        (tmp_path / name).touch()
    process.poll.return_value = None
    search = HybridSearch(HaydarConfig(folders=[str(tmp_path)], excluded_patterns=[]))
    results = search.search("hit", limit=2, mode="keyword")

    process.kill.assert_called_once()
    process.wait.assert_called_once()
    assert [(r.filename, r.snippet) for r in results] == [
        ("b.txt", "first hit"),
        ("a.txt", "third hit"),
    ]
    process.wait.assert_called_once()


@pytest.mark.parametrize("mode", ["semantic", "keyword"])
@pytest.mark.parametrize("query", ["fruit", "FRUIT.txt"])
def test_exact_filename_outranks_content(tmp_path, tmp_haydar, mode, query, request):
    from contextlib import closing
    from unittest.mock import Mock

    from haydar.indexer.cache import FileCache

    root = tmp_path / "library"
    root.mkdir()
    title = root / "Fruit.txt"
    other = root / "other.txt"
    title.write_text("Compass bearings")
    other.write_text("fruit.txt")
    with closing(FileCache()) as cache:
        cache.set(str(title), 1, 16, "a", 1)
        cache.set(str(other), 1, 5, "b", 1)
    store = Mock()
    store.query.return_value = [
        {"id": str(p), "metadata": {"file_path": str(p)}, "distance": 0.1}
        for p in (other, title)
    ]
    search = HybridSearch(HaydarConfig(folders=[str(root)], excluded_patterns=[]), store=store)
    if mode == "keyword":
        request.getfixturevalue("real_rg")
    results = search.search(query, limit=2, mode=mode)
    assert results[0].filename == title.name
    assert results[0].snippet == "Exact filename match"
    assert [r.filename for r in results] == [title.name, other.name]


@pytest.mark.parametrize("mode", ["semantic", "keyword"])
def test_partial_titles_rank_after_exact_matches(tmp_path, tmp_haydar, mode, request):
    from contextlib import closing
    from unittest.mock import Mock

    from haydar.indexer.cache import FileCache

    if mode == "keyword":
        request.getfixturevalue("real_rg")
    root = tmp_path / "fruit library"
    root.mkdir()
    names = ["Summer Fruit Notes.txt", "Fruit basket.txt", "fruit.txt", "other.txt", "fruit secret.txt"]
    with closing(FileCache()) as cache:
        for name in names:
            path = root / name
            path.write_text("Compass bearings")
            cache.set(str(path), 1, 16, "a", 1)
    store = Mock()
    store.query.return_value = []
    config = HaydarConfig(folders=[str(root)], excluded_patterns=["fruit secret.txt"])
    search = HybridSearch(config, store=store)
    results = search.search("FRUIT", mode=mode)
    assert [r.filename for r in results] == names[2::-1]
    assert results[-1].snippet == "Filename match"
    assert search.search("fruit", mode=mode, limit=1)[0].filename == "fruit.txt"
    assert search.search("ruit not", mode=mode)[0].filename == names[0]
