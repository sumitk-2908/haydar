"""Phase J. All disk changes use disposable Haydar profiles."""

import hashlib
import logging
from contextlib import closing
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from haydar import models, ripgrep
from haydar.cli import app
from haydar.config import HaydarConfig
from haydar.indexer.cache import FileCache
from haydar.indexer.engine import IndexSnapshot
from haydar.logging_setup import DiagnosticFormatter
from haydar.search.indexing_status import get_index_summary, health_details
from haydar.search.maintenance import clear_index, uninstall_files
from haydar.search.store import VectorStore, VectorStoreError


def test_snapshot_requires_exact_revision_and_all_digests(tmp_haydar, monkeypatch):
    root = tmp_haydar / "models"
    name = HaydarConfig().embedding_model
    snapshots = root / models._model_cache_name(name) / "snapshots"
    digest = hashlib.sha256(b"ok").hexdigest()
    monkeypatch.setattr(models, "SHA256", {"tokenizer.json": digest, "model.safetensors": digest})
    wrong = snapshots / ("c" * 40)
    wrong.mkdir(parents=True)
    for filename in models.SHA256:
        (wrong / filename).write_bytes(b"ok")
    assert models.local_snapshot(name, root) is None
    right = snapshots / models.REVISION
    wrong.rename(right)
    assert models.local_snapshot(name, root) == right
    (right / "tokenizer.json").write_bytes(b"no")
    assert models.local_snapshot(name, root) is None
    monkeypatch.setattr("haydar.setup._default_model_prefetcher", lambda *a: pytest.fail("network"))
    with pytest.raises(VectorStoreError, match="Repair"):
        VectorStore(HaydarConfig())


def test_ripgrep_retry_keeps_previous_binary_and_discards_bad_archive(tmp_path, monkeypatch):
    asset = ripgrep.get_release_asset()
    cache = tmp_path / ".cache"
    cache.mkdir()
    (cache / asset).write_bytes(b"partial")
    binary = tmp_path / ripgrep._executable_name(ripgrep.platform.system().lower())
    binary.write_bytes(b"previous")

    def interrupted(url, target):
        target.write_bytes(b"truncated")
        raise TimeoutError

    monkeypatch.setattr(ripgrep, "_download", interrupted)
    with pytest.raises(ripgrep.RipgrepError):
        ripgrep.ensure_ripgrep(tmp_path, repair=True)
    assert not list(cache.iterdir())
    assert binary.read_bytes() == b"previous"


def test_freshness_survives_unavailable_scan_and_empty_is_separate(tmp_haydar, tmp_path):
    folder = str(tmp_path / "library")
    config = HaydarConfig(folders=[folder])
    with closing(FileCache()) as cache:
        cache.set("a", 1, 1, "a", 1)
        cache.set("b", 1, 0, "b", 0, disposition="empty")
        cache.set("c", 1, 0, "c", 0, disposition="ocr_deferred")
        cache.record_scan(IndexSnapshot(covered_roots=(folder,)), 2, 3)
        cache.record_scan(IndexSnapshot(unavailable_roots=(folder,), skipped_size=4, errors=5), 2, 3)
    message = health_details(config)
    assert folder in message and "unavailable" in message and "never" not in message
    assert "1 searchable, 1 empty, 1 waiting for OCR" in message
    assert "4 oversized, 2 unsupported, 3 excluded" in message and "5 read errors" in message
    assert get_index_summary().indexed_file_count == 1


def test_clear_scope_and_refuse_mixed_profile(tmp_haydar, tmp_path):
    config = HaydarConfig(folders=[str(tmp_path)], search_ready=True, initial_index_state="complete")
    config.save()
    original = tmp_path / "document.txt"
    unrelated = tmp_haydar / "db" / "original.txt"
    private = tmp_haydar / "cache" / ("a" * 64 + ".txt")
    generated = tmp_haydar / "db/generations" / ("f" * 32) / "chroma.sqlite3"
    generated.parent.mkdir(parents=True)
    for path in (original, unrelated, private, generated):
        path.write_bytes(b"unchanged")
    with pytest.raises(ValueError, match="Unrecognized"):
        uninstall_files(tmp_haydar)
    clear_index(config)
    assert not generated.exists() and not private.exists()
    assert original.read_bytes() == unrelated.read_bytes() == b"unchanged"
    saved = HaydarConfig.load()
    assert saved.folders == config.folders and not saved.search_ready
    assert saved.initial_index_state == "not_started"


def test_diagnostics_exclude_payload_and_traceback():
    try:
        raise PermissionError("private folder")
    except PermissionError as exc:
        record = logging.LogRecord("haydar.search", logging.WARNING, "private.py", 10,
                                   "private document %s", ("private query",), (type(exc), exc, exc.__traceback__))
    message = DiagnosticFormatter().format(record)
    assert "PermissionError" in message and "private" not in message


def test_update_switch_round_trip(qtbot, tmp_haydar, monkeypatch):
    from haydar.ui.settings import SettingsWindow

    config = HaydarConfig(folders=[], update_check_interval_hours=48)
    config.save()
    window = SettingsWindow(config)
    qtbot.addWidget(window)
    window.updates_check.setChecked(False)
    window._on_cancel()
    assert window.updates_check.isChecked()
    window.updates_check.setChecked(False)
    window._apply()
    assert HaydarConfig.load().update_check_interval_hours == 0
    check = Mock()
    monkeypatch.setattr("haydar.updater.get_latest_version", check)
    assert CliRunner().invoke(app, ["update-check"]).exit_code == 0
    check.assert_not_called()


def test_safe_activation_and_failed_shortcut_replacement(qtbot, tmp_haydar, tmp_path, monkeypatch):
    from haydar.ui.window import SearchWindow

    monkeypatch.setattr(SearchWindow, "_start_staleness_check", lambda self: None)
    window = SearchWindow(HaydarConfig(folders=[str(tmp_path)], excluded_patterns=[], update_check_interval_hours=0))
    qtbot.addWidget(window)
    old = Mock(hotkey="<ctrl>+<space>")
    window._hotkey_listener = old
    candidate = Mock()
    candidate.start.return_value = False
    monkeypatch.setattr("haydar.ui.window.HotkeyListener", lambda *a: candidate)
    assert not window.prepare_hotkey("<alt>+a")
    assert window._hotkey_listener is old
    old.stop.assert_not_called()
    candidate.start.return_value = True
    assert window.prepare_hotkey("<alt>+a")
    window.finish_hotkey("save failed")
    candidate.stop.assert_called_once()
    assert window._hotkey_listener is old

    window._results_current = True
    explorer = Mock()
    start = Mock(side_effect=OSError)
    monkeypatch.setattr("subprocess.Popen", explorer)
    monkeypatch.setattr("os.startfile", start, raising=False)
    for name in ("test.PS1", "x.lnk", "x.url", "x.bat", "x.py"):
        path = tmp_path / name
        path.touch()
        window.open_file(str(path))
        explorer.assert_called_with(["explorer", "/select,", str(path)])
    start.assert_not_called()
    path = tmp_path / "doc.txt"
    path.touch()
    window.open_file(str(path))
    assert "default app" in window.status_label.text()
    path.unlink()
    window.open_file(str(path))
    start.assert_called_once()


def test_profile_mismatch_leaves_data_in_place(tmp_haydar, tmp_path):
    HaydarConfig(folders=[]).save()
    before = (tmp_haydar / "config.json").read_bytes()
    result = CliRunner().invoke(app, ["uninstall", "--yes", "--remove-data", "--profile", str(tmp_path)])
    assert result.exit_code == 1
    assert (tmp_haydar / "config.json").read_bytes() == before


def test_system_contrast_uses_windows_palette(qapp, monkeypatch):
    import ctypes
    import sys

    from haydar.ui import theme

    class Colors(theme.ThemeColors):
        BG_CARD = "card"
        TEXT_PRIMARY = "ink"
        PRIMARY_FILL = "button"
        PRIMARY_INK = "label"

    def preferences(action, size, output, flags):
        assert action == 0x42
        output._obj.flags = 1
        return True

    monkeypatch.setattr(theme, "ThemeColors", Colors)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "windll", Mock(user32=Mock(SystemParametersInfoW=preferences)), raising=False)
    app = Mock()
    app.palette.return_value = qapp.palette()
    theme.apply_system_contrast(app)
    assert Colors.BG_CARD == Colors.PRIMARY_INK == qapp.palette().window().color().name()
    assert Colors.TEXT_PRIMARY == Colors.PRIMARY_FILL == qapp.palette().windowText().color().name()
    app.setStyleSheet.assert_called_once()
