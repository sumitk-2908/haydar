import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QAccessible
from PySide6.QtWidgets import QApplication

from haydar.config import HaydarConfig
from haydar.search.hybrid import SearchEvent, SearchResult
from haydar.ui.window import SearchWindow


@pytest.fixture(autouse=True)
def isolate_window(tmp_haydar, monkeypatch):
    monkeypatch.setattr(SearchWindow, "_start_update_check", lambda self: None)
    monkeypatch.setattr(SearchWindow, "_start_staleness_check", lambda self: None)
    monkeypatch.setattr(
        "haydar.ui.window.HybridSearch.__init__", lambda self, config: None
    )


def test_search_window_accessibility(qtbot, tmp_path):
    config = HaydarConfig(folders=[str(tmp_path)], initialized=True)
    window = SearchWindow(config)
    qtbot.addWidget(window)

    # Check search input
    assert window.search_input.accessibleName() == "Search query"
    assert "search" in window.search_input.accessibleDescription().lower()

    # Check window title
    assert window.windowTitle() == "Haydar — File Search"

    for mode in ("keyword", "semantic"):
        button = getattr(window, f"{mode}_mode_btn")
        assert button.accessibleName() == f"{mode.title()} search mode"
        assert button.accessibleDescription()
        qtbot.mouseClick(button, Qt.LeftButton)
        assert window.search_mode == mode
        interface = QAccessible.queryAccessibleInterface(button)
        assert interface.text(QAccessible.Name) == button.accessibleName()
        assert interface.state().checked
        assert window.keyword_mode_btn.isChecked() == (mode == "keyword")
        assert window.semantic_mode_btn.isChecked() == (mode == "semantic")

    # Check scroll area
    assert window.scroll_area.accessibleName() == "Search results area"

    # Check status and skipped labels
    assert window.status_label.accessibleName() == "Search status"
    assert window.skipped_label.accessibleName() == "Skipped files warning"

    # Check settings button
    assert window.settings_btn.accessibleName() == "Settings"

    # Check update banner buttons
    assert window._update_label.accessibleName() == "Update available status"
    assert window._download_btn.accessibleName() == "Download update"
    assert window._dismiss_btn.accessibleName() == "Dismiss update"

    # Check update banner dynamic text
    window.on_update_available("1.0.0")
    assert "1.0.0" in window._update_label.accessibleDescription()

    # Check plain-text dynamic content for status
    window.on_search_results(
        [
            SearchResult(
                file_path="a",
                filename="a",
                folder="b",
                snippet="c",
                score=1.0,
                file_type=".txt",
                modified_time=0.0,
            )
        ]
    )
    assert window.status_label.accessibleDescription() == "1 results found"

    window.on_search_error("Test error")
    description = window.status_label.accessibleDescription()
    assert description.startswith("Error: Test error")
    assert "Full log:" in description

    window.on_skipped_files(["file1.txt"])
    assert "1 files skipped" in window.skipped_label.accessibleDescription()


@pytest.fixture
def active_window(qtbot, tmp_path):
    window = SearchWindow(HaydarConfig(folders=[str(tmp_path)], excluded_patterns=[], initialized=True))
    qtbot.addWidget(window)
    window.show()
    window.activateWindow()
    window.search_input.setFocus()
    qtbot.waitUntil(window.search_input.hasFocus)
    return window


def test_search_window_keyboard_controls(qtbot, active_window):
    window = active_window
    field = window.search_input
    qtbot.keyClick(field, Qt.Key_Space)
    assert field.text() == " "
    qtbot.keyClick(field, Qt.Key_Tab)
    assert QApplication.focusWidget() is window.keyword_mode_btn
    qtbot.keyClick(window.keyword_mode_btn, Qt.Key_Space)
    assert window.search_mode == "keyword"
    assert window.keyword_mode_btn.hasFocus()
    qtbot.keyClick(window.keyword_mode_btn, Qt.Key_Tab)
    assert window.semantic_mode_btn.hasFocus()
    qtbot.keyClick(window.semantic_mode_btn, Qt.Key_Tab)
    assert window.settings_btn.hasFocus()
    qtbot.keyClick(window.settings_btn, Qt.Key_Tab, Qt.ShiftModifier)
    assert window.semantic_mode_btn.hasFocus()
    field.setFocus()
    qtbot.keyClick(field, Qt.Key_Tab, Qt.ControlModifier)
    assert window.search_mode == "semantic"
    assert field.hasFocus()


def test_result_activation(qtbot, active_window, tmp_path, monkeypatch):
    from unittest.mock import Mock

    window = active_window
    field = window.search_input
    path = tmp_path / "sample.txt"
    path.touch()
    opened, revealed = Mock(), Mock()
    monkeypatch.setattr("os.startfile", opened, raising=False)
    monkeypatch.setattr("subprocess.Popen", revealed)
    field.setText("sample")
    window.search_timer.stop()
    result = SearchResult(str(path), path.name, str(tmp_path), ".txt", "sample", 1, 0)
    qtbot.keyClick(field, Qt.Key_Return)
    opened.assert_not_called()
    window.on_search_results([result])
    for key, modifiers in (
        (Qt.Key_Return, Qt.NoModifier),
        (Qt.Key_Enter, Qt.KeypadModifier),
    ):
        qtbot.keyClick(field, key, modifiers)
        opened.assert_called_once_with(str(path))
        opened.reset_mock()
        window.show()
        field.setFocus()
    qtbot.keyClick(field, Qt.Key_Return, Qt.ControlModifier)
    revealed.assert_called_once_with(["explorer", "/select,", str(path)])
    window.show()
    field.setFocus()
    old = window._active_request_id
    field.setText("new")
    window._on_search_event(SearchEvent(old, "complete", [result]))
    qtbot.keyClick(field, Qt.Key_Return)
    qtbot.keyClick(field, Qt.Key_Enter, Qt.ControlModifier | Qt.KeypadModifier)
    window.on_search_error("failed")
    qtbot.keyClick(field, Qt.Key_Return)
    opened.assert_not_called()
    assert revealed.call_count == 1


def test_stale_queued_request_is_not_relabelled():
    from unittest.mock import Mock

    from haydar.ui.window import SearchWorker

    engine = Mock()
    worker = SearchWorker(engine)
    worker.set_request_id(2)
    worker.do_search("obsolete", "keyword", 5, 1)
    engine.events.assert_not_called()


def test_keyboard_navigation_and_escape(active_window, qtbot, monkeypatch, tmp_path):
    from unittest.mock import Mock

    window = active_window
    field = window.search_input
    rows = [SearchResult(str(tmp_path / name), name, str(tmp_path), ".txt", name, 1, 0) for name in ("a", "b")]
    window.on_search_results(rows)
    qtbot.keyClick(field, Qt.Key_Down)
    assert window.results_list.get_selected_result() == rows[1]
    qtbot.keyClick(field, Qt.Key_Up)
    assert window.results_list.get_selected_result() == rows[0]
    monkeypatch.setattr(window.preview_pane, "preview", Mock())
    qtbot.keyClick(field, Qt.Key_F3)
    assert window.preview_pane.isVisible()
    qtbot.keyClick(field, Qt.Key_Escape)
    assert window.preview_pane.isHidden() and window.isVisible()
    qtbot.keyClick(field, Qt.Key_Escape)
    assert window.isHidden()
