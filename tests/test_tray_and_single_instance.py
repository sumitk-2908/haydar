"""Single-instance activation and system tray lifecycle."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from PySide6.QtWidgets import QApplication

from haydar.application import ApplicationService
from haydar.config import HaydarConfig
from haydar.indexer.engine import IndexSnapshot, JobOutcome, JobPhase
from haydar.ui.application import (
    GuiApplicationController,
    _build_tray_icon,
    _format_tray_tooltip,
)
from haydar.ui.single_instance import SingleInstanceGuard, server_name_for_dir


def test_server_name_is_unique_per_data_dir(tmp_path):
    a = server_name_for_dir(tmp_path / "profile-a")
    b = server_name_for_dir(tmp_path / "profile-b")
    assert a != b
    assert a == server_name_for_dir(tmp_path / "profile-a")


def test_single_instance_guard_blocks_second_owner_and_activates_first(qtbot, tmp_path):
    name = server_name_for_dir(tmp_path)
    primary = SingleInstanceGuard(name)
    secondary = SingleInstanceGuard(name)

    assert primary.acquire() is True
    assert primary.is_owner is True

    activations = []
    primary.activation_requested.connect(lambda: activations.append(True))

    assert secondary.acquire() is False
    qtbot.waitUntil(lambda: len(activations) == 1, timeout=2000)

    primary.release()
    assert primary.is_owner is False

    # After release, a new instance can claim ownership cleanly.
    assert secondary.acquire() is True
    secondary.release()


def test_tray_tooltip_and_icon_generation(qtbot):
    icon = _build_tray_icon()
    assert not icon.isNull()

    assert _format_tray_tooltip(IndexSnapshot(outcome=JobOutcome.COMPLETE)) == "Haydar — Ready"
    assert _format_tray_tooltip(IndexSnapshot(outcome=JobOutcome.PAUSED)) == "Haydar — Indexing paused"
    assert (
        _format_tray_tooltip(
            IndexSnapshot(
                phase=JobPhase.EXTRACTING,
                outcome=None,
                discovered=10,
                examined=4,
                discovery_complete=True,
            )
        )
        == "Haydar — Indexing (4 of 10)"
    )


def test_tray_menu_updates_and_cleans_up_on_shutdown(qtbot, tmp_haydar):
    config = HaydarConfig(
        folders=[str(tmp_haydar)],
        folders_configured=True,
        search_ready=True,
        initial_index_state="complete",
    )
    search_window = MagicMock()
    search_window.index_band = None
    search_window._hotkey_listener = None

    service = ApplicationService(config, watcher_factory=None)
    fake_tray = MagicMock()
    fake_tray.isVisible.return_value = True

    with (
        patch("haydar.ui.application.create_search_window", return_value=search_window),
        patch("haydar.ui.application.QSystemTrayIcon.isSystemTrayAvailable", return_value=True),
        patch("haydar.ui.application.QSystemTrayIcon", return_value=fake_tray),
    ):
        ctrl = GuiApplicationController(
            QApplication.instance(), config, service=service
        )
        ctrl.start()
        fake_tray.show.assert_called_once()
        assert ctrl._tray_open_action.text() == "Open Haydar"
        ctrl._tray_open_action.trigger()
        search_window.raise_.assert_called_once()
        search_window._hotkey_listener = MagicMock(hotkey="<alt>+<shift>+j")
        ctrl._sync_hotkey_hint()
        assert ctrl._tray_open_action.text() == "Open Haydar\tAlt+Shift+J"
        assert ctrl._tray_mode_action.text().endswith("Ctrl+Tab")

        ctrl._on_snapshot(
            IndexSnapshot(phase=JobPhase.EXTRACTING, outcome=None, discovered=5)
        )
        assert ctrl._tray_toggle_index_action.text() == "Pause indexing"
        assert ctrl._tray_toggle_index_action.isEnabled() is True

        ctrl._on_snapshot(IndexSnapshot(outcome=JobOutcome.PAUSED))
        assert ctrl._tray_toggle_index_action.text() == "Resume indexing"

        ctrl.shutdown()
        fake_tray.hide.assert_called_once()
