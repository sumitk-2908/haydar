"""Search errors, stale requests, result feedback and folder changes."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from PySide6.QtWidgets import QApplication

from haydar.application import ApplicationService
from haydar.config import HaydarConfig
from haydar.search.hybrid import HybridSearch, SearchEvent, SearchResult
from haydar.search.indexing_status import IndexSummary, get_index_summary
from haydar.search.store import VectorStoreError
from haydar.ui.application import GuiApplicationController
from haydar.ui.window import SearchWindow


def _disable_search(monkeypatch):
    def mock_init(self, config):
        pass

    monkeypatch.setattr(SearchWindow, "_start_update_check", lambda self: None)
    monkeypatch.setattr(SearchWindow, "_start_staleness_check", lambda self: None)
    monkeypatch.setattr("haydar.ui.window.HybridSearch.__init__", mock_init)


def test_semantic_error_event(tmp_haydar):
    config = HaydarConfig(folders=[str(tmp_haydar.parent)])
    hybrid = HybridSearch(config)
    fake_store = MagicMock()
    fake_store.query.side_effect = VectorStoreError("Index corrupt", hint="Rebuild index")
    hybrid._store = fake_store

    event, = hybrid.events("hello", request_id=12)
    assert event.status == "error" and event.request_id == 12
    emitted = event.error
    assert "Index corrupt" in emitted
    assert "Rebuild index" in emitted


def test_search_debounce_is_decoupled_from_watcher_debounce(qtbot, tmp_haydar, monkeypatch):
    _disable_search(monkeypatch)
    config = HaydarConfig(
        folders=[],
        initialized=True,
        watcher_debounce_seconds=2.5,
        search_debounce_ms=120,
    )
    window = SearchWindow(config)
    qtbot.addWidget(window)
    assert window.search_timer.interval() == 120
    window.close()


def test_trigger_search_shows_searching_state_and_discards_stale_request(
    qtbot, tmp_haydar, monkeypatch
):
    _disable_search(monkeypatch)
    config = HaydarConfig(folders=[str(tmp_haydar.parent)], excluded_patterns=[], initialized=True)
    window = SearchWindow(config)
    qtbot.addWidget(window)

    window.search_input.setText("budget")
    window._trigger_search()
    first_id = window._active_request_id
    assert window.status_label.text() == "Searching…"
    assert not window._searching_bar.isHidden()

    window.search_input.setText("architecture")
    window._trigger_search()
    second_id = window._active_request_id
    assert second_id > first_id

    stale = [
        SearchResult("old.txt", "old.txt", "", ".txt", "stale", 0.5, 0.0)
    ]
    window._on_search_event(SearchEvent(first_id, "partial", stale))
    # Stale response must be ignored: still searching for the newer query.
    assert window.status_label.text() == "Searching…"

    path = tmp_haydar.parent / "new.txt"
    path.touch()
    fresh = [
        SearchResult(str(path), "new.txt", "", ".txt", "fresh", 0.9, 0.0)
    ]
    window._on_search_event(SearchEvent(second_id, "complete", fresh))
    window._on_search_event(SearchEvent(first_id, "error", error="obsolete"))
    window._on_search_event(SearchEvent(first_id, "complete", warnings=["obsolete"]))
    assert window.skipped_label.isHidden()
    assert window.status_label.text() == "1 results found"
    assert window._searching_bar.isHidden()
    assert window.height() == SearchWindow.BASE_RESULTS_HEIGHT
    window.close()


def test_empty_results_show_context_and_keyword_fallback(qtbot, tmp_haydar, monkeypatch):
    _disable_search(monkeypatch)
    monkeypatch.setattr(
        "haydar.ui.window.get_index_summary",
        lambda is_indexing=False: IndexSummary(indexed_file_count=42, is_indexing=is_indexing),
    )
    config = HaydarConfig(folders=[str(tmp_haydar.parent)], initialized=True)
    window = SearchWindow(config)
    qtbot.addWidget(window)
    window.search_input.setText("nonexistent")
    window.on_search_results([])

    assert "42" in window.status_label.text()
    assert "1 folder" in window.status_label.text()
    assert not window._try_keyword_btn.isHidden()
    window.close()


def test_search_error_shows_retry_button(qtbot, tmp_haydar, monkeypatch):
    _disable_search(monkeypatch)
    config = HaydarConfig(folders=[str(tmp_haydar.parent)], initialized=True)
    window = SearchWindow(config)
    qtbot.addWidget(window)
    window.on_search_error("Semantic model missing")

    assert not window._retry_search_btn.isHidden()
    assert window._searching_bar.isHidden()
    window.close()


def test_index_progress_bar_is_inside_container_card(qtbot, tmp_haydar, monkeypatch):
    _disable_search(monkeypatch)
    config = HaydarConfig(folders=[], initialized=True)
    window = SearchWindow(config)
    qtbot.addWidget(window)

    assert window.index_band.progress.parentWidget() is window.index_band
    assert window.container.isAncestorOf(window.index_band.progress)
    assert window.BASE_RESULTS_HEIGHT == 530
    window.close()


def test_staleness_catch_up_button_emits_signal(qtbot, tmp_haydar, monkeypatch):
    _disable_search(monkeypatch)
    config = HaydarConfig(folders=[], initialized=True)
    window = SearchWindow(config)
    qtbot.addWidget(window)
    window._on_staleness_result(5)

    assert "haydar watch" not in window._staleness_label.text().lower()
    with qtbot.waitSignal(window.catch_up_requested, timeout=1000):
        window._staleness_catchup_btn.click()
    assert window._staleness_banner.isHidden()
    window.close()


def test_config_folder_change_triggers_apply_folder_change(qtbot, tmp_haydar, monkeypatch):
    _disable_search(monkeypatch)
    old_dir = tmp_haydar.parent / "old"
    new_dir = tmp_haydar.parent / "new"
    old_dir.mkdir()
    new_dir.mkdir()
    config = HaydarConfig(
        folders=[str(old_dir)],
        folders_configured=True,
        search_ready=True,
        initial_index_state="complete",
    )
    window = SearchWindow(config)
    qtbot.addWidget(window)
    service = ApplicationService(config, watcher_factory=None)
    applied = []
    service.apply_folder_change = lambda folders: applied.append(list(folders))

    with patch("haydar.ui.application.create_search_window", return_value=window):
        ctrl = GuiApplicationController(
            QApplication.instance(), config, service=service
        )
        ctrl.start()
        # Simulate SettingsWindow mutating config.folders in place before emitting.
        config.folders = [str(new_dir)]
        window.on_config_changed(config)
        qtbot.waitUntil(lambda: applied == [[str(new_dir)]], timeout=3000)

    assert applied == [[str(new_dir)]]
    ctrl.shutdown()
    window.close()


def test_get_index_summary_returns_zero_when_cache_empty(tmp_haydar):
    summary = get_index_summary()
    assert summary.indexed_file_count == 0


def test_keyword_terminals(real_rg, tmp_path, monkeypatch):
    root = tmp_path / "selected"
    root.mkdir()
    (root / "hit.txt").write_text("-needle")
    (root / "secret.txt").write_text("-needle")
    search = HybridSearch(HaydarConfig(folders=[str(root)], excluded_patterns=["secret.txt"]))
    for i, (pattern, status, count) in enumerate([
        ("needle", "complete", 1), ("miss", "complete", 0),
        ("[", "error", 0), ("-needle", "complete", 1),
    ]):
        events = list(search.events(pattern, mode="keyword", request_id=i))
        assert [e.status for e in events if e.status != "partial"] == [status]
        assert all(e.request_id == i for e in events)
        assert len(events[-1].results) == count
    for i in range(150):
        (root / f"{i}.txt").write_text("needle")
    import subprocess
    import threading
    cancel = threading.Event()
    children = []
    popen = subprocess.Popen

    def capture(*args, **kwargs):
        children.append(popen(*args, **kwargs))
        return children[-1]

    monkeypatch.setattr(subprocess, "Popen", capture)
    stream = search.events("needle", 100, "keyword", cancel, 7)
    assert next(stream).status == "partial"
    cancel.set()
    assert [(e.request_id, e.status) for e in stream] == [(7, "cancelled")]
    assert children[0].returncode is not None
    events = list(search.events("needle", 40, "keyword"))
    assert events[-1].status == "complete" and len(events[-1].results) == 40
    search.config.folders.append(str(root.parent / "missing"))
    event = list(search.events("needle", 200, "keyword"))[-1]
    assert event.warnings and len(event.results) == 151
    search.config.folders.pop(0)
    assert list(search.events("needle", mode="keyword"))[-1].status == "error"
    search.config.folders.clear()
    assert search.search("needle", mode="keyword") == []


def test_refill_and_external_revocation(tmp_path, tmp_haydar):
    live = tmp_path / "live.txt"
    live.touch()
    hidden = tmp_haydar / "private.txt"
    hidden.touch()
    config = HaydarConfig(folders=[str(tmp_path)], excluded_patterns=[])
    config.save()
    store = MagicMock()
    rows = [{"id": str(i), "metadata": {"file_path": str(p)}, "document": "résumé"}
            for i, p in enumerate([hidden, hidden, hidden, live])]
    store.query.side_effect = lambda q, n_results: rows[:n_results]
    search = HybridSearch(config, store=store)
    assert [r.filename for r in search.search("résumé", 1)] == ["live.txt"]
    assert store.query.call_count == 2
    other = HaydarConfig.load()
    other.folders.clear()
    other.save()
    assert search.search("résumé") == []
    assert store.query.call_count == 2
