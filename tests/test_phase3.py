"""Phase 3 tests: honest semantic errors, responsive search, feedback, folder re-index."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from PySide6.QtWidgets import QApplication

from haydar.application import ApplicationService
from haydar.config import HaydarConfig
from haydar.search.hybrid import HybridSearch, SearchResult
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


def test_semantic_error_emitted_when_worker_is_provided(tmp_haydar):
    config = HaydarConfig(folders=[])
    hybrid = HybridSearch(config)
    fake_store = MagicMock()
    fake_store.query.side_effect = VectorStoreError("Index corrupt", hint="Rebuild index")
    hybrid._store = fake_store

    worker = MagicMock()
    results = list(hybrid.search_stream("hello", mode="semantic", worker=worker))

    assert results == []
    worker.error_occurred.emit.assert_called_once()
    emitted = worker.error_occurred.emit.call_args.args[0]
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
    config = HaydarConfig(folders=[str(tmp_haydar)], initialized=True)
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
    window._on_search_results_with_id(first_id, stale)
    # Stale response must be ignored: still searching for the newer query.
    assert window.status_label.text() == "Searching…"

    fresh = [
        SearchResult("new.txt", "new.txt", "", ".txt", "fresh", 0.9, 0.0)
    ]
    window._on_search_results_with_id(second_id, fresh)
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
    config = HaydarConfig(folders=[str(tmp_haydar)], initialized=True)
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
    config = HaydarConfig(folders=[str(tmp_haydar)], initialized=True)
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
    old_dir = tmp_haydar / "old"
    new_dir = tmp_haydar / "new"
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
