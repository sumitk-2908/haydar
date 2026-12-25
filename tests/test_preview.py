from pathlib import Path

import docx
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage

from haydar.config import HaydarConfig
from haydar.search.hybrid import SearchResult
from haydar.ui.preview import PreviewPane, _load
from haydar.ui.window import SearchWindow


def result(path: Path):
    return SearchResult(str(path), path.name, str(path.parent), path.suffix, "needle", 0.9, 0)


def test_preview_then_open(qtbot, tmp_haydar, tmp_path, monkeypatch):
    monkeypatch.setattr(SearchWindow, "_start_update_check", lambda self: None)
    monkeypatch.setattr(SearchWindow, "_start_staleness_check", lambda self: None)
    monkeypatch.setattr("haydar.ui.window.HybridSearch.__init__", lambda self, config: None)
    opened = []
    monkeypatch.setattr("haydar.ui.window.os.startfile", opened.append, raising=False)
    window = SearchWindow(HaydarConfig(folders=[str(tmp_path)], excluded_patterns=[], initialized=True))
    qtbot.addWidget(window)
    path = tmp_path / "second.txt"
    path.write_text("<b>needle</b>\nmore context", encoding="utf-8")
    window.show()
    window.on_search_results([result(tmp_path / "first.txt"), result(path)])
    compact = window.geometry()
    qtbot.mouseClick(window.results_list.items[1].preview_button, Qt.LeftButton)
    pane = window.preview_pane
    qtbot.waitUntil(pane.open_button.isEnabled)
    assert pane.text.isReadOnly()
    assert pane.text.toPlainText() == "<b>needle</b>\nmore context"
    assert pane.text.textCursor().selectedText() == "needle"
    assert not pane.isWindow()
    assert window.scroll_area.geometry().right() < pane.geometry().left()
    assert pane.width() >= 260
    assert window.width() <= window.screen().availableGeometry().width()
    previous = pane._request
    qtbot.keyClick(window.search_input, Qt.Key_Up)
    assert not pane.open_button.isEnabled()
    pane._display(previous, "Late result", "wrong file", True)
    assert pane.text.toPlainText() == ""
    qtbot.waitUntil(lambda: "no longer found" in pane.status.text())
    qtbot.keyClick(window.search_input, Qt.Key_Down)
    qtbot.waitUntil(pane.open_button.isEnabled)
    qtbot.keyClick(pane.text, Qt.Key_Escape)
    assert pane.isHidden()
    assert window.width() == compact.width()
    assert window.isVisible()
    assert window.results_list.selected_index == 1
    qtbot.keyClick(window.search_input, Qt.Key_F3)
    pane = window.preview_pane
    qtbot.waitUntil(pane.open_button.isEnabled)
    assert not opened
    qtbot.mouseClick(pane.open_button, Qt.LeftButton)
    assert opened == [str(path)]
    assert not window.isVisible()


def test_missing_file(qtbot, tmp_path):
    pane = PreviewPane()
    qtbot.addWidget(pane)
    pane.preview(result(tmp_path / "gone.txt"), "")
    qtbot.waitUntil(lambda: "no longer found" in pane.status.text())
    assert not pane.open_button.isEnabled()


def test_pdf_preview(tmp_path):
    path = tmp_path / "example.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(300, 300)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page["/Resources"][NameObject("/Font")] = DictionaryObject({NameObject("/F1"): font})
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 30 100 Td (needle) Tj ET")
    page[NameObject("/Contents")] = stream
    writer.write(path)
    assert "needle" in _load(path)[1]


def test_preview_formats(tmp_path):
    path = tmp_path / "sample.docx"
    document = docx.Document()
    document.add_paragraph("sample text")
    document.save(path)
    assert "sample text" in _load(path)[1]
    path = tmp_path / "image.png"
    image = QImage(1200, 600, QImage.Format_RGB32)
    image.fill(Qt.red)
    assert image.save(str(path))
    assert _load(path)[1].width() == 600
    path = tmp_path / "large.txt"
    path.write_bytes(b"x" * 200000)
    status, body = _load(path)
    assert "Partial" in status
    assert len(body) < 200000


def test_late_match_preview_is_labelled(qtbot, tmp_path):
    path = tmp_path / "late.txt"
    path.write_text("x" * 200000 + "needle")
    pane = PreviewPane()
    qtbot.addWidget(pane)
    row = result(path)
    row.match_start = 200000
    pane.preview(row, "needle")
    qtbot.waitUntil(pane.open_button.isEnabled)
    assert "outside preview" in pane.status.text()
    assert "needle" in pane.text.toPlainText()


def test_scope_change_rejects_queued_preview_and_activation(qtbot, tmp_haydar, tmp_path, monkeypatch):
    from unittest.mock import Mock

    monkeypatch.setattr(SearchWindow, "_start_update_check", lambda self: None)
    monkeypatch.setattr(SearchWindow, "_start_staleness_check", lambda self: None)
    monkeypatch.setattr(SearchWindow, "_restart_hotkey", lambda *args: None)
    opened = Mock()
    monkeypatch.setattr("os.startfile", opened, raising=False)
    config = HaydarConfig(folders=[str(tmp_path)], excluded_patterns=[])
    window = SearchWindow(config)
    qtbot.addWidget(window)
    path = tmp_path / "private.txt"
    path.write_text("needle")
    row = result(path)
    window.on_search_results([row])
    window.preview_file(row, "needle")
    old = window.preview_pane._request
    window.on_skipped_files(["obsolete"])
    config.excluded_patterns = ["PRIVATE.txt"]
    config.save()
    window.on_config_changed(config)
    window.preview_pane._display(old, "obsolete", "needle", True)
    window.open_file(str(path))
    opened.assert_not_called()
    assert window.results_list.get_selected_result() is None
    assert not window.preview_pane.text.toPlainText()
    assert window.skipped_label.isHidden()
    assert path.read_text() == "needle"


def test_slow_preview_keeps_only_latest_selection(qtbot, tmp_path, monkeypatch):
    import threading

    from PySide6.QtCore import QTimer

    pane = PreviewPane()
    qtbot.addWidget(pane)
    running = threading.Event()
    release = threading.Event()
    reads = []

    def load(path, cancel):
        reads.append(path.name)
        if len(reads) == 1:
            running.set()
            release.wait(5)
        return "Text preview", path.name

    monkeypatch.setattr("haydar.ui.preview._load", load)
    pane.preview(result(tmp_path / "slow.txt"), "")
    qtbot.waitUntil(running.is_set)
    try:
        for i in range(10):
            pane.preview(result(tmp_path / f"{i}.txt"), "")
            pane._timer.stop()
            pane._start_load()
        tick = []
        QTimer.singleShot(10, lambda: tick.append(True))
        qtbot.waitUntil(lambda: bool(tick), timeout=500)
        assert reads == ["slow.txt"]
    finally:
        release.set()
    qtbot.waitUntil(lambda: pane.text.toPlainText() == "9.txt")
    assert reads == ["slow.txt", "9.txt"]
