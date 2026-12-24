"""Batch sizes, progress, store reuse and the first-run search handoff."""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

from PySide6.QtWidgets import QApplication

from haydar.application import ApplicationService
from haydar.config import HaydarConfig
from haydar.indexer.engine import (
    RAMP_BATCH_SIZES,
    IndexingEngine,
    IndexSnapshot,
    JobControl,
    JobOutcome,
    JobPhase,
    _Batch,
)
from haydar.indexer.jobs import IndexJobCoordinator
from haydar.ui.application import GuiApplicationController


def test_batch_ramps_64_128_256_and_respects_config_cap():
    cfg = HaydarConfig(embedding_batch_size=500)
    batch = _Batch(cfg)
    assert batch.max_chunks == RAMP_BATCH_SIZES[0] == 64

    batch.ids.append("a")
    batch.take()
    assert batch.max_chunks == RAMP_BATCH_SIZES[1] == 128

    batch.ids.append("b")
    batch.take()
    assert batch.max_chunks == RAMP_BATCH_SIZES[2] == 256

    # Small explicit config cap must never be exceeded.
    small = _Batch(HaydarConfig(embedding_batch_size=2))
    assert small.max_chunks == 2


def test_cache_only_flush_does_not_advance_batch_ramp():
    batch = _Batch(HaydarConfig(embedding_batch_size=500))
    batch.cache_entries.append(MagicMock())
    batch.take()
    assert batch.max_chunks == 64


def test_extracting_snapshots_are_throttled(tmp_haydar):
    docs = tmp_haydar.parent / "docs"
    docs.mkdir()
    for i in range(40):
        (docs / f"f{i:03d}.txt").write_text(f"hello world file {i}", encoding="utf-8")

    cfg = HaydarConfig(folders=[str(docs)], excluded_patterns=[], embedding_batch_size=256)
    fake_store = MagicMock()
    snapshots: list[tuple[JobPhase, JobOutcome | None]] = []

    with (
        patch("haydar.indexer.engine.VectorStore", return_value=fake_store),
        IndexingEngine(cfg, allow_download=False) as engine,
    ):
        engine.run_job(
            on_snapshot=lambda s: snapshots.append((s.phase, s.outcome)),
        )

    extracting = [p for p, o in snapshots if p is JobPhase.EXTRACTING and o is None]
    assert len(extracting) < 40
    assert snapshots[-1] == (JobPhase.COMPLETE, JobOutcome.COMPLETE)


def test_light_first_discovery_orders_text_before_pdf(tmp_haydar):
    docs = tmp_haydar.parent / "docs"
    docs.mkdir()
    (docs / "aaa_heavy.pdf").write_bytes(b"%PDF-1.4")
    (docs / "zzz_light.txt").write_text("light", encoding="utf-8")

    cfg = HaydarConfig(folders=[str(docs)], excluded_patterns=[])
    with IndexingEngine(cfg, allow_download=False) as engine:
        items = list(engine.discover(JobControl(), force=True))

    assert [i.path.name for i in items] == ["zzz_light.txt", "aaa_heavy.pdf"]


def test_shared_store_reused_across_setup_indexing_and_warmup(tmp_haydar):
    docs = tmp_haydar.parent / "docs"
    docs.mkdir()
    (docs / "note.txt").write_text("alpha beta gamma", encoding="utf-8")

    cfg = HaydarConfig(folders=[str(docs)], excluded_patterns=[])
    fake_store = MagicMock()
    fake_store.get_stats.return_value = {"files_indexed": 0, "chunks_stored": 0, "db_size_bytes": 0}
    fake_store.query.return_value = []

    class _FakeSetup:
        def __init__(self):
            self.last_store = fake_store

        def prepare_search(self, *, progress_callback=None, cancel_event=None):
            cfg.search_ready = True
            return cfg

    service = ApplicationService(
        cfg,
        setup_coordinator=_FakeSetup(),
        watcher_factory=None,
    )
    service.prepare_search()
    assert service.get_shared_store() is fake_store

    # Warm-up uses the exact same store instance (zero second disk load).
    service.warmup_search()
    fake_store.query.assert_called_once_with("haydar warm up", n_results=1)

    # Default job coordinator passes the shared store into IndexingEngine.
    service.jobs.start_initial()
    assert service.jobs.wait_for_terminal(timeout=10)
    fake_store.add_documents.assert_called()


def test_strict_onboarding_runs_prereqs_index_warmup_then_handoff(qtbot, tmp_haydar):
    order: list[str] = []
    config = HaydarConfig(folders=[str(tmp_haydar)], search_ready=False)

    class _FakeEngine:
        def run_job(self, **kwargs):
            order.append("index")
            snap = IndexSnapshot(
                phase=JobPhase.COMPLETE,
                outcome=JobOutcome.COMPLETE,
                discovered=2,
                examined=2,
                committed_files=2,
                discovery_complete=True,
            )
            cb = kwargs.get("on_snapshot")
            if cb:
                cb(snap)
            return snap

        def close(self):
            pass

    service = ApplicationService(
        config,
        job_coordinator=IndexJobCoordinator(
            config, engine_factory=lambda _c: _FakeEngine()
        ),
        watcher_factory=None,
    )
    service.warmup_search = lambda: order.append("warmup")

    setup_window = MagicMock()
    setup_window.verified_store = None
    setup_window.setup_thread = None
    setup_window.worker = None
    setup_window.close.side_effect = lambda: order.append("close_setup")

    search_window = MagicMock()
    search_window.index_band = None
    search_window.toggle.side_effect = lambda: order.append("show_search")

    with (
        patch("haydar.ui.application.SetupWindow", return_value=setup_window),
        patch(
            "haydar.ui.application.create_search_window", return_value=search_window
        ),
    ):
        ctrl = GuiApplicationController(
            QApplication.instance(), config, service=service
        )
        ctrl.start()
        # Simulate SetupWorker completing prerequisites.
        config.search_ready = True
        ctrl._on_prereqs_ready(config)

        qtbot.waitUntil(lambda: ctrl.search_window is search_window, timeout=5000)

    assert order == ["index", "warmup", "show_search", "close_setup"]
    assert ctrl.setup_window is None
    ctrl.shutdown()


def test_pause_and_exit_persists_user_pause_and_quits(qtbot, tmp_haydar):
    block = threading.Event()
    config = HaydarConfig(
        folders=[str(tmp_haydar)],
        folders_configured=True,
        search_ready=True,
        initial_index_state="not_started",
    )

    class _PausableEngine:
        def run_job(self, **kwargs):
            control = kwargs["control"]
            while not block.is_set() and not control.should_stop:
                time.sleep(0.01)
            snap = IndexSnapshot(
                phase=JobPhase.PAUSING,
                outcome=JobOutcome.PAUSED,
                committed_files=1,
            )
            kwargs["on_snapshot"](snap)
            return snap

        def close(self):
            pass

    service = ApplicationService(
        config,
        job_coordinator=IndexJobCoordinator(
            config, engine_factory=lambda _c: _PausableEngine()
        ),
        watcher_factory=None,
    )
    setup_window = MagicMock()
    setup_window.setup_thread = None
    setup_window.worker = None

    quit_called = []
    with patch("haydar.ui.application.SetupWindow", return_value=setup_window):
        ctrl = GuiApplicationController(
            QApplication.instance(), config, service=service
        )
        ctrl.app = MagicMock()
        ctrl.app.quit.side_effect = lambda: quit_called.append(True)
        ctrl.start()
        ctrl._on_pause_exit()
        block.set()
        assert service.jobs.wait_for_terminal(timeout=5)
        qtbot.waitUntil(lambda: len(quit_called) == 1, timeout=5000)

    assert config.initial_index_state == "paused"
    assert config.initial_index_pause_reason == "user"
    ctrl.shutdown()
