"""Phase D ownership and settings regression tests, using disposable profiles."""

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from haydar.application import ApplicationService
from haydar.cli import app
from haydar.config import ConfigFormatError, HaydarConfig, SettingsRevision
from haydar.indexer.engine import IndexSnapshot, JobOutcome, JobPhase
from haydar.indexer.jobs import IndexJobCoordinator
from haydar.ownership import profile_writer


def _env(root):
    return dict(
        os.environ,
        HAYDAR_HOME=str(root),
        QT_QPA_PLATFORM="offscreen",
        PYTHONPATH=str(Path("src").resolve()),
    )


def test_simultaneous_desktop_launches_activate_one_controller(tmp_haydar):
    script = """
from PySide6.QtCore import QTimer
from haydar.config import HaydarConfig
from haydar.ui import application

class Controller:
    interrupted = False
    def __init__(self, app, config, instance_guard):
        self.app = app
        self.service = self
        instance_guard.activation_requested.connect(self.activated)
    def start(self):
        print("owner", flush=True)
        QTimer.singleShot(10000, self.app.quit)
    def activated(self):
        print("activated", flush=True)
        self.app.quit()

application.GuiApplicationController = Controller
application.run_gui_application(HaydarConfig())
"""
    children = [
        subprocess.Popen(
            [sys.executable, "-c", script],
            env=_env(tmp_haydar),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    try:
        results = [proc.communicate(timeout=25) for proc in children]
        assert all(proc.returncode == 0 for proc in children), results
        assert sorted(out.strip() for out, _ in results) == ["", "owner\nactivated"]
    finally:
        for proc in children:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def test_gui_blocks_cli_writers_but_not_keyword_or_other_profile(tmp_haydar):
    HaydarConfig(folders=[], search_ready=True, initial_index_state="running").save()
    runner = CliRunner()
    with profile_writer("Haydar desktop"):
        for command in [
            ["watch"],
            ["reindex", "--yes"],
            ["ocr", "backfill"],
            ["init"],
            ["config", "--set-model", "other"],
            ["uninstall", "--yes"],
            ["status"],
        ]:
            result = runner.invoke(app, command)
            assert result.exit_code == 1, result.output
            assert "PID" in result.output and "tray" in result.output
        assert runner.invoke(app, ["search", "test", "-m", "keyword"]).exit_code == 0
        for home, code in [(tmp_haydar, 1), (tmp_haydar.parent / "other", 0)]:
            result = subprocess.run(
                [sys.executable, "-m", "haydar", "config", "--set-hotkey", "<alt>+x"],
                env=_env(home),
                capture_output=True,
                timeout=20,
            )
            assert result.returncode == code, result
    assert HaydarConfig.load().initial_index_state == "running"
    assert runner.invoke(app, ["config", "--set-hotkey", "<alt>+x"]).exit_code == 0


@pytest.mark.parametrize(
    "invalid",
    [
        {"chunk_size": 20, "chunk_overlap": 20},
        {"chunk_overlap": -1},
        {"results_limit": 0},
        {"results_limit": True},
        {"window_opacity": 102},
        {"watcher_debounce_seconds": float("nan")},
        {"search_debounce_ms": -1},
        {"size_limits": {"text": -1}},
        {"embedding_batch_size": 0},
        {"config_format_version": "999"},
        {"folders": "C:\\Docs"},
    ],
)
def test_invalid_config_rejected(invalid):
    with pytest.raises(ConfigFormatError):
        HaydarConfig.from_raw(invalid)


def test_read_error_is_not_quarantined(tmp_haydar, monkeypatch):
    HaydarConfig(folders=[]).save()
    monkeypatch.setattr(
        Path, "read_text", MagicMock(side_effect=PermissionError("busy"))
    )
    with pytest.raises(ConfigFormatError, match="busy"):
        HaydarConfig.load()
    assert (tmp_haydar / "config.json").exists()
    assert not list(tmp_haydar.glob("*.corrupt-*"))


def test_rapid_changes_and_stale_lifecycle_save(tmp_haydar, tmp_path):
    config = HaydarConfig(folders=[], unknown_keys={"extension": 3})
    config.save()
    stale = HaydarConfig.load()
    engine = MagicMock()
    engine.run_job.return_value = IndexSnapshot(
        phase=JobPhase.COMPLETE, outcome=JobOutcome.COMPLETE
    )
    jobs = IndexJobCoordinator(config, engine_factory=lambda _: engine)
    service = ApplicationService(config, job_coordinator=jobs)
    for name in ("first", "last"):
        folder = tmp_path / name
        folder.mkdir()
        service.apply_folder_change([str(folder)])
    assert jobs.wait_for_terminal(5)
    with pytest.raises(ConfigFormatError):
        stale.save()
    with pytest.raises(ConfigFormatError):
        service.apply_settings(SettingsRevision.capture(stale))
    persisted = HaydarConfig.load()
    assert persisted.settings_revision == 2
    assert persisted.initial_index_state == "complete"
    assert persisted.folders == [str(folder)]
    assert persisted.unknown_keys == {"extension": 3}


@pytest.mark.parametrize("failure", ["wait", "replace", "watcher"])
def test_failed_commit_leaves_revision_unchanged(
    tmp_haydar, tmp_path, monkeypatch, failure
):
    config = HaydarConfig(folders=[], initial_index_state="complete")
    config.save()
    service = ApplicationService(config)
    if failure == "wait":
        monkeypatch.setattr(service.jobs, "wait_for_terminal", lambda timeout: False)
    elif failure == "watcher":
        monkeypatch.setattr(
            service, "stop_watcher", MagicMock(side_effect=TimeoutError())
        )
    else:
        monkeypatch.setattr(
            os, "replace", MagicMock(side_effect=PermissionError("locked"))
        )
    with pytest.raises(OSError):
        service.apply_folder_change([str(tmp_path)])
    assert config == HaydarConfig.load()
    assert config.settings_revision == 0 and not config.folders


def test_cancel_reopen_save_uses_current_lifecycle(qtbot, tmp_haydar):
    from haydar.ui.settings import SettingsWindow

    config = HaydarConfig(folders=[])
    config.save()
    settings = SettingsWindow(config)
    qtbot.addWidget(settings)
    settings.limit_spin.setValue(5)
    settings._on_cancel()
    config.initial_index_state = "complete"
    config.save()
    settings.show_settings()
    assert settings.limit_spin.value() == 10
    settings.limit_spin.setValue(17)
    settings._apply()
    assert settings.config is config
    assert config.results_limit == 17
    assert HaydarConfig.load().initial_index_state == "complete"


def test_stale_copy_cannot_undo_a_direct_edit(tmp_haydar):
    config = HaydarConfig(folders=[])
    config.save()
    other = HaydarConfig.load()
    other.results_limit = 7
    other.save()
    with pytest.raises(ConfigFormatError):
        config.save()
    assert HaydarConfig.load().results_limit == 7


def test_cli_validation_and_window_route(tmp_haydar, monkeypatch):
    runner = CliRunner()
    HaydarConfig(folders=[], search_ready=True).save()
    for args in (
        ["search", "x", "-n", "0"],
        ["config", "--set-hotkey", "bad chord"],
        ["config", "--set-model", " "],
    ):
        assert runner.invoke(app, args).exit_code == 1
    assert HaydarConfig.load().settings_revision == 0
    launch = MagicMock()
    monkeypatch.setattr("haydar.ui.application.run_gui_application", launch)
    assert runner.invoke(app, ["search"]).exit_code == 0
    launch.assert_called_once()


def test_managed_save_publishes_after_drain(qtbot, tmp_haydar, tmp_path):
    import threading
    from types import SimpleNamespace

    from PySide6.QtWidgets import QApplication

    from haydar.ui.application import GuiApplicationController
    from haydar.ui.settings import SettingsWindow

    config = HaydarConfig(folders=[], initial_index_state="complete")
    config.save()
    engine = MagicMock()
    engine.run_job.return_value = IndexSnapshot(
        phase=JobPhase.COMPLETE, outcome=JobOutcome.COMPLETE
    )
    jobs = IndexJobCoordinator(config, engine_factory=lambda _: engine)
    service = ApplicationService(config, job_coordinator=jobs)
    controller = GuiApplicationController(
        QApplication.instance(), config, service=service
    )
    window = SettingsWindow(config)
    qtbot.addWidget(window)
    controller._wire_status_controls(SimpleNamespace(_settings_window=window))
    started = threading.Event()
    release = threading.Event()

    def stop():
        started.set()
        assert release.wait(5)

    service.stop_watcher = stop
    window._pending_folders = [str(tmp_path)]
    try:
        window._apply()
        assert started.wait(3)
        assert not window.isEnabled()
        assert not config.folders and not HaydarConfig.load().folders
        release.set()
        qtbot.waitUntil(window.isEnabled, timeout=5000)
        assert jobs.wait_for_terminal(5)
        assert HaydarConfig.load().folders == [str(tmp_path)]
        assert config.settings_revision == 1
    finally:
        release.set()
        controller.shutdown()
