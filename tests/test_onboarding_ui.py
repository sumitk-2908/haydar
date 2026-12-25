"""Tests for Phase 1: lazy imports, download progress, spinner, and SetupWindow."""

from __future__ import annotations

import subprocess
import sys
import threading
import time

from PySide6.QtGui import QPixmap

from haydar.config import HaydarConfig
from haydar.setup import (
    SetupCancelled,
    SetupCoordinator,
    SetupEvent,
    SetupPhase,
)
from haydar.ui.onboarding import SetupWindow
from haydar.ui.spinner import HaydarSpinner, ShimmerProgressBar


class _StubStore:
    def embed_probe(self, text: str = "probe") -> int:
        return 384

    def get_stats(self) -> dict:
        return {"files_indexed": 0, "chunks_stored": 0, "db_size_bytes": 0}

    def verify_readable(self) -> None:
        return None


def test_importing_ui_application_does_not_load_heavy_ai_libraries():
    code = (
        "import sys, haydar.ui.application; "
        "bad = [m for m in ('chromadb', 'sentence_transformers', 'torch') if m in sys.modules]; "
        "assert not bad, bad"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_setup_coordinator_emits_model_download_progress(tmp_haydar):
    docs = tmp_haydar.parent / "Documents"
    docs.mkdir()
    config = HaydarConfig(folders=[str(docs)])
    events: list[SetupEvent] = []
    rg = tmp_haydar / "rg.exe"
    rg.write_bytes(b"rg")

    def fake_prefetch(model_name, models_dir, cb, cancel_event):
        assert cb is not None
        cb(
            SetupEvent(
                phase=SetupPhase.PREPARING_MODEL,
                status="progress",
                message="Downloading AI search model… 40.0 / 80.0 MB (50%)",
                completed=40_000_000,
                total=80_000_000,
            )
        )
        cb(
            SetupEvent(
                phase=SetupPhase.PREPARING_MODEL,
                status="progress",
                message="Downloading AI search model… 80.0 / 80.0 MB (100%)",
                completed=80_000_000,
                total=80_000_000,
            )
        )

    coord = SetupCoordinator(
        config,
        store_factory=lambda _c, _dl: _StubStore(),
        ripgrep_locator=lambda: rg,
        ripgrep_verifier=lambda _p: None,
        model_prefetcher=fake_prefetch,
    )
    coord.prepare_search(progress_callback=events.append)

    dl_events = [
        e for e in events if e.phase is SetupPhase.PREPARING_MODEL and e.total is not None
    ]
    assert len(dl_events) == 2
    assert dl_events[0].completed == 40_000_000
    assert dl_events[1].completed == 80_000_000
    assert coord.last_store is not None


def test_setup_coordinator_honours_cancel_during_model_prefetch(tmp_haydar):
    docs = tmp_haydar.parent / "Documents"
    docs.mkdir()
    config = HaydarConfig(folders=[str(docs)])
    rg = tmp_haydar / "rg.exe"
    rg.write_bytes(b"rg")
    cancel_event = threading.Event()

    def fake_prefetch(_name, _dir, _cb, ev):
        ev.set()
        raise SetupCancelled("cancelled")

    coord = SetupCoordinator(
        config,
        store_factory=lambda _c, _dl: _StubStore(),
        ripgrep_locator=lambda: rg,
        ripgrep_verifier=lambda _p: None,
        model_prefetcher=fake_prefetch,
    )
    try:
        coord.prepare_search(cancel_event=cancel_event)
        raise AssertionError("Expected SetupCancelled")
    except SetupCancelled:
        pass
    assert config.search_ready is False


def test_spinner_and_shimmer_bar_render_and_respect_visibility(qtbot, monkeypatch):
    monkeypatch.setattr("haydar.ui.spinner.prefers_reduced_motion", lambda: False)
    spinner = HaydarSpinner(size=72)
    bar = ShimmerProgressBar(height=8)
    qtbot.addWidget(spinner)
    qtbot.addWidget(bar)

    spinner.show()
    bar.show()
    assert spinner._timer.isActive()
    assert bar._timer.isActive()

    pixmap = QPixmap(72, 72)
    spinner.render(pixmap)
    bar_pm = QPixmap(200, 8)
    bar.resize(200, 8)
    bar.render(bar_pm)

    bar.set_progress(0.5)
    assert bar.progress == 0.5
    bar.set_progress(1.0)
    assert not bar._timer.isActive()

    spinner.set_state("done")
    assert not spinner._timer.isActive()

    spinner.set_state("active")
    spinner.hide()
    assert not spinner._timer.isActive()

    # Reduced motion must keep both timers stopped even when visible.
    monkeypatch.setattr("haydar.ui.spinner.prefers_reduced_motion", lambda: True)
    spinner.show()
    bar.set_indeterminate()
    assert not spinner._timer.isActive()
    assert not bar._timer.isActive()


def test_setup_window_shows_download_progress_and_inline_retry(qtbot, tmp_haydar):
    config = HaydarConfig(folders=[str(tmp_haydar)])
    attempts = {"count": 0}

    class _FakeCoord:
        def __init__(self, cfg):
            self.cfg = cfg
            self.last_store = None

        def prepare_search(self, *, progress_callback=None, cancel_event=None):
            attempts["count"] += 1
            if progress_callback is not None:
                progress_callback(
                    SetupEvent(
                        phase=SetupPhase.PREPARING_MODEL,
                        status="progress",
                        message="Downloading AI search model… 40.0 / 80.0 MB (50%)",
                        completed=40,
                        total=80,
                    )
                )
            if attempts["count"] == 1:
                raise RuntimeError("Offline: network unreachable")
            self.last_store = _StubStore()
            return self.cfg

    win = SetupWindow(config, coordinator_factory=_FakeCoord)
    qtbot.addWidget(win)

    qtbot.waitUntil(lambda: bool(win.failure_message), timeout=3000)
    assert "Offline" in win.status_label.text()
    assert not win.retry_button.isHidden()
    assert not win.view_log_button.isHidden()
    assert win.cancel_button.text() == "Close"

    ready_payloads = []
    win.ready.connect(ready_payloads.append)
    win.retry_button.click()
    qtbot.waitUntil(lambda: len(ready_payloads) == 1, timeout=3000)
    assert attempts["count"] == 2
    assert win.verified_store is not None
    win.close()


def test_setup_window_folder_review_persists_selection(qtbot, tmp_haydar, monkeypatch):
    import haydar.ui.onboarding as onboarding_mod

    docs = tmp_haydar.parent / "Documents"
    desktop = tmp_haydar.parent / "Desktop"
    downloads = tmp_haydar.parent / "Downloads"
    for p in (docs, desktop, downloads):
        p.mkdir()
        (p / "note.txt").write_text("hello", encoding="utf-8")

    monkeypatch.setattr(onboarding_mod, "get_documents_folder", lambda: docs)
    monkeypatch.setattr(
        onboarding_mod,
        "get_optional_default_folders",
        lambda: [("Desktop", desktop), ("Downloads", downloads)],
    )
    import haydar.config as config_mod

    monkeypatch.setattr(config_mod, "CONFIG_PATH", tmp_haydar / "config.json")
    monkeypatch.setattr(config_mod, "HAYDAR_DIR", tmp_haydar)

    config = HaydarConfig(folders=[str(docs)])
    win = SetupWindow(config, auto_start=False)
    qtbot.addWidget(win)

    assert win.selected_folders() == [str(docs)]
    win._toggle_folders_panel()
    assert not win.folders_panel.isHidden()

    # Wait briefly for background folder scan badges to populate.
    qtbot.waitUntil(
        lambda: all(
            b.text() and b.text() != "Scanning…" for b in win._folder_badges.values()
        ),
        timeout=5000,
    )

    # Toggle Desktop on and verify persistence.
    desktop_key = next(
        k for k, cb in win._folder_checkboxes.items() if cb.text() == "Desktop"
    )
    win._folder_checkboxes[desktop_key].setChecked(True)
    assert str(desktop) in config.folders
    assert config.folders_configured is True
    assert (tmp_haydar / "config.json").is_file()
    win.close()
    # Give scan threads a moment to exit cleanly.
    time.sleep(0.05)


def test_is_model_cached_rejects_partial_snapshots(tmp_haydar):
    from haydar.search.store import _model_cache_name
    from haydar.setup import _is_model_cached

    models_dir = tmp_haydar / "models"
    snapshot = models_dir / _model_cache_name("all-MiniLM-L6-v2") / "snapshots" / "rev1"
    snapshot.mkdir(parents=True)

    # Tiny metadata files alone (left behind after a timed-out download) must
    # not be mistaken for a complete model snapshot.
    (snapshot / "README.md").write_text("hi", encoding="utf-8")
    (snapshot / "config.json").write_text("{}", encoding="utf-8")
    assert _is_model_cached("all-MiniLM-L6-v2", models_dir) is False

    # Empty weight file is also incomplete.
    weights = snapshot / "model.safetensors"
    weights.write_bytes(b"")
    assert _is_model_cached("all-MiniLM-L6-v2", models_dir) is False

    weights.write_bytes(b"weights")
    # Wrong revision and missing tokenizer/pooling are still incomplete.
    assert _is_model_cached("all-MiniLM-L6-v2", models_dir) is False


def test_is_model_cached_accepts_pytorch_weights_without_safetensors(tmp_haydar):
    from haydar.search.store import _model_cache_name
    from haydar.setup import _is_model_cached

    models_dir = tmp_haydar / "models"
    snapshot = models_dir / _model_cache_name("legacy-model") / "snapshots" / "rev1"
    snapshot.mkdir(parents=True)
    (snapshot / "config.json").write_text("{}", encoding="utf-8")
    (snapshot / "pytorch_model.bin").write_bytes(b"weights")
    commit = "a" * 40
    ref = snapshot.parent.parent / "refs/main"
    ref.parent.mkdir()
    ref.write_text(commit)
    for name in ("modules.json", "tokenizer_config.json", "tokenizer.json"):
        (snapshot / name).write_text("{}")
    snapshot.rename(snapshot.with_name(commit))
    assert _is_model_cached("legacy-model", models_dir) is True


def test_default_model_prefetcher_filters_unused_weights_and_tracks_dynamic_total(
    tmp_haydar, monkeypatch
):
    from haydar.models import REVISION
    from haydar.setup import _default_model_prefetcher

    cached = iter((False, True))
    monkeypatch.setattr("haydar.setup._is_model_cached", lambda *args: next(cached))

    models_dir = tmp_haydar / "models"
    captured: dict = {}
    events: list[SetupEvent] = []

    class _FakeHfApi:
        def list_repo_files(self, repo_id, revision):
            assert revision == REVISION
            captured["listed_repo"] = repo_id
            return [
                "config.json",
                "modules.json",
                "model.safetensors",
                "pytorch_model.bin",
                "onnx/model.onnx",
                "openvino/openvino_model.bin",
                "tf_model.h5",
                "rust_model.ot",
            ]

    def _fake_snapshot_download(*, repo_id, cache_dir, ignore_patterns, max_workers, tqdm_class, **kwargs):
        assert kwargs["revision"] == REVISION
        captured["repo_id"] = repo_id
        captured["ignore_patterns"] = ignore_patterns
        captured["max_workers"] = max_workers

        # Simulate huggingface_hub 2.x creating both a transfer bar and a
        # reconstruct bar with total=0 and growing total dynamically.
        transfer_bar = tqdm_class(desc="Downloading bytes", total=0, unit="B")
        reconstruct_bar = tqdm_class(
            desc="Reconstructing (incomplete total...)", total=0, unit="B"
        )
        file_bar = tqdm_class(desc="Fetching files", total=5, unit="it")

        reconstruct_bar.total = 100_000
        transfer_bar.total = 125_000
        transfer_bar.update(40_000)
        reconstruct_bar.update(40_000)
        file_bar.update(1)
        reconstruct_bar.update(60_000)

    monkeypatch.setattr("huggingface_hub.HfApi", _FakeHfApi)
    monkeypatch.setattr("huggingface_hub.snapshot_download", _fake_snapshot_download)

    _default_model_prefetcher("all-MiniLM-L6-v2", models_dir, events.append, None)

    assert captured["repo_id"] == "sentence-transformers/all-MiniLM-L6-v2"
    assert captured["max_workers"] == 2
    assert "onnx/*" in captured["ignore_patterns"]
    assert "openvino/*" in captured["ignore_patterns"]
    assert "tf_model*" in captured["ignore_patterns"]
    assert "rust_model*" in captured["ignore_patterns"]
    assert "pytorch_model.bin" in captured["ignore_patterns"]

    # First event reports real partial progress (40%), not 100%, and transfer
    # bar bytes were not double-counted.
    assert len(events) >= 2
    assert events[0].completed == 40_000
    assert events[0].total == 100_000
    assert "(40%)" in events[0].message
    assert events[-1].completed == 100_000
    assert events[-1].total == 100_000
    assert "(100%)" in events[-1].message


def test_build_ignore_patterns_keeps_pytorch_bin_when_no_safetensors(monkeypatch):
    from haydar.setup import _build_ignore_patterns

    class _FakeHfApi:
        def list_repo_files(self, repo_id, revision):
            assert revision is None
            return ["config.json", "pytorch_model.bin", "onnx/model.onnx"]

    monkeypatch.setattr("huggingface_hub.HfApi", _FakeHfApi)
    patterns = _build_ignore_patterns("sentence-transformers/legacy-model")
    assert "onnx/*" in patterns
    assert "pytorch_model.bin" not in patterns


def test_default_model_prefetcher_uses_exact_repo_total_and_eta(
    tmp_haydar, monkeypatch
):
    from types import SimpleNamespace

    from haydar.models import REVISION
    from haydar.setup import _default_model_prefetcher

    cached = iter((False, True))
    monkeypatch.setattr("haydar.setup._is_model_cached", lambda *args: next(cached))

    models_dir = tmp_haydar / "models"
    events: list[SetupEvent] = []
    clock = {"now": 100.0}

    monkeypatch.setattr("haydar.setup.time.monotonic", lambda: clock["now"])

    class _FakeHfApi:
        def model_info(self, repo_id, revision, files_metadata=False):
            assert revision == REVISION
            assert files_metadata is True
            return SimpleNamespace(
                siblings=[
                    SimpleNamespace(rfilename="config.json", size=1_000),
                    SimpleNamespace(rfilename="model.safetensors", size=90_000_000),
                    SimpleNamespace(rfilename="tokenizer.json", size=999_000),
                    # Excluded duplicate / unused weights must NOT inflate total.
                    SimpleNamespace(rfilename="pytorch_model.bin", size=90_000_000),
                    SimpleNamespace(rfilename="onnx/model.onnx", size=90_000_000),
                    SimpleNamespace(rfilename="tf_model.h5", size=90_000_000),
                ]
            )

    def _fake_snapshot_download(*, repo_id, cache_dir, ignore_patterns, max_workers, tqdm_class, **kwargs):
        assert kwargs["revision"] == REVISION
        # Even though reconstruct_bar starts at total=0 and only reports a small
        # growing total, progress must use the exact 91,000,000-byte total.
        reconstruct_bar = tqdm_class(
            desc="Reconstructing (incomplete total...)", total=0, unit="B"
        )
        reconstruct_bar.total = 10_000_000
        clock["now"] = 100.5
        reconstruct_bar.update(5_000_000)
        clock["now"] = 102.5
        reconstruct_bar.update(20_000_000)
        clock["now"] = 104.5
        reconstruct_bar.update(66_000_000)

    monkeypatch.setattr("huggingface_hub.HfApi", _FakeHfApi)
    monkeypatch.setattr("huggingface_hub.snapshot_download", _fake_snapshot_download)

    _default_model_prefetcher("all-MiniLM-L6-v2", models_dir, events.append, None)

    expected_total = 91_000_000
    assert events[0].completed == 0
    assert events[0].total == expected_total
    assert "Calculating…" in events[0].message

    # Early partial progress shows exact denominator (not 100/100%).
    assert events[1].completed == 5_000_000
    assert events[1].total == expected_total
    assert "(5%)" in events[1].message
    assert "Calculating…" in events[1].message

    # After >= 2s and >= 256 KB downloaded, ETA is calculated and shown.
    assert events[2].completed == 25_000_000
    assert events[2].total == expected_total
    assert "left" in events[2].message

    # Final completion event hits 100% with exact total.
    assert events[-1].completed == expected_total
    assert events[-1].total == expected_total
    assert "(100%)" in events[-1].message


def test_setup_window_separate_pause_and_exit_during_download(qtbot, tmp_haydar):
    config = HaydarConfig(folders=[str(tmp_haydar)])
    attempts = {"count": 0}
    started_first = threading.Event()

    class _FakeCoord:
        def __init__(self, cfg):
            self.cfg = cfg
            self.last_store = None

        def prepare_search(self, *, progress_callback=None, cancel_event=None):
            attempts["count"] += 1
            if progress_callback is not None:
                progress_callback(
                    SetupEvent(
                        phase=SetupPhase.PREPARING_MODEL,
                        status="progress",
                        message="Downloading AI search model… 45.0 / 90.0 MB (50%) · ~10s left",
                        completed=45_000_000,
                        total=90_000_000,
                    )
                )
            if attempts["count"] == 1:
                started_first.set()
                while cancel_event is not None and not cancel_event.is_set():
                    time.sleep(0.01)
                raise SetupCancelled("paused")
            self.last_store = _StubStore()
            return self.cfg

    win = SetupWindow(config, coordinator_factory=_FakeCoord)
    qtbot.addWidget(win)
    assert win.pause_button.text() == "Pause"
    assert win.cancel_button.text() == "Exit"

    assert started_first.wait(timeout=3.0)
    qtbot.waitUntil(lambda: win.progress_bar.progress == 0.5, timeout=3000)

    win.pause_button.click()
    qtbot.waitUntil(lambda: win._mode == "paused", timeout=3000)
    assert win.progress_bar.progress == 0.5
    assert not win.resume_button.isHidden()
    assert win.pause_button.isHidden()
    assert win.cancel_button.text() == "Close"

    # Clicking Resume Setup restarts the setup worker and completes cleanly.
    ready_payloads = []
    win.ready.connect(ready_payloads.append)
    win.resume_button.click()
    qtbot.waitUntil(lambda: len(ready_payloads) == 1, timeout=3000)
    assert attempts["count"] == 2
    win.close()


def test_setup_window_pause_during_indexing_does_not_exit(qtbot, tmp_haydar):
    config = HaydarConfig(folders=[str(tmp_haydar)])
    win = SetupWindow(config, auto_start=False)
    qtbot.addWidget(win)
    win.begin_indexing_stage()

    pause_only = []
    pause_and_exit = []
    win.pause_requested.connect(lambda: pause_only.append(True))
    win.pause_exit_requested.connect(lambda: pause_and_exit.append(True))

    win.pause_button.click()
    assert pause_only == [True]
    assert pause_and_exit == []
    win.close()


def test_setup_window_exit_warns_only_when_active(qtbot, tmp_haydar, monkeypatch):
    config = HaydarConfig(folders=[str(tmp_haydar)])
    win = SetupWindow(config, auto_start=False)
    qtbot.addWidget(win)
    win.begin_indexing_stage()

    confirm_calls = []
    allow_exit = {"value": False}

    def _fake_confirm():
        confirm_calls.append(win._mode)
        return allow_exit["value"]

    monkeypatch.setattr(win, "_confirm_exit", _fake_confirm)

    exits = []
    win.pause_exit_requested.connect(lambda: exits.append(True))

    # User chooses "Keep Setup Running" — nothing happens.
    win.cancel_button.click()
    assert confirm_calls == ["indexing"]
    assert exits == []

    # User chooses "Exit Anyway" — pause_exit_requested fires.
    allow_exit["value"] = True
    win.cancel_button.click()
    assert confirm_calls == ["indexing", "indexing"]
    assert exits == [True]

    # When already paused, Close does NOT prompt for confirmation.
    win.show_resumable_pause("Paused.")
    confirm_calls.clear()
    win.cancel_button.click()
    assert confirm_calls == []
    win.close()
