"""Watcher contract: bounded queue, one serialized writer, safe handoff.

The properties under test are the ones §10 of the first-run contract names:
events are coalesced per canonical path into a *bounded* queue, exactly one
consumer applies them through the shared writer lock, move/delete ordering
survives coalescing, and a folder-set change stops, reconciles, and restarts
rather than mutating a live observer.
"""

import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from watchdog.events import (
    FileCreatedEvent,
    FileDeletedEvent,
    FileModifiedEvent,
    FileMovedEvent,
)

from haydar.application import ApplicationService
from haydar.config import HaydarConfig
from haydar.indexer.jobs import IndexJobCoordinator
from haydar.indexer.watcher import (
    FileWatcher,
    SerializedWriter,
    WatchEventQueue,
    WriteKind,
    _WatchEventHandler,
)


class _Clock:
    """A manual clock, so debounce behaviour is tested without sleeping."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock():
    return _Clock()


@pytest.fixture
def config(tmp_haydar):
    cfg = HaydarConfig(folders=[r"C:\Docs"], excluded_patterns=[])
    cfg.watcher_debounce_seconds = 0.1
    return cfg


def _queue(clock, **kwargs):
    kwargs.setdefault("debounce_seconds", 0.0)
    return WatchEventQueue(time_source=clock, **kwargs)


def _drain(queue) -> list[tuple[WriteKind, str]]:
    items = []
    while True:
        item = queue.pop_due(timeout=0)
        if item is None:
            return items
        items.append((item.kind, str(item.path)))


# -- queue: bounding --------------------------------------------------------


def test_queue_never_grows_past_its_capacity(clock):
    queue = _queue(clock, capacity=4)

    for index in range(50):
        queue.submit(WriteKind.INDEX, rf"C:\Docs\file-{index}.txt")

    assert len(queue) == 4
    assert queue.dropped == 46


def test_overflow_is_reported_once_per_burst_so_a_catch_up_can_run(clock):
    overflows = []
    queue = _queue(clock, capacity=2, on_overflow=lambda: overflows.append(1))

    for index in range(10):
        queue.submit(WriteKind.INDEX, rf"C:\Docs\file-{index}.txt")

    # One report for the burst, not one per dropped event.
    assert overflows == [1]
    assert queue.dropped == 8


def test_overflow_can_be_reported_again_after_the_queue_drains(clock):
    overflows = []
    queue = _queue(clock, capacity=2, on_overflow=lambda: overflows.append(1))

    for index in range(6):
        queue.submit(WriteKind.INDEX, rf"C:\Docs\a-{index}.txt")
    _drain(queue)
    for index in range(6):
        queue.submit(WriteKind.INDEX, rf"C:\Docs\b-{index}.txt")

    assert overflows == [1, 1]


def test_the_oldest_pending_write_is_the_one_dropped(clock):
    queue = _queue(clock, capacity=2)

    queue.submit(WriteKind.INDEX, r"C:\Docs\old.txt")
    queue.submit(WriteKind.INDEX, r"C:\Docs\mid.txt")
    queue.submit(WriteKind.INDEX, r"C:\Docs\new.txt")

    remaining = [path for _kind, path in queue.snapshot()]
    assert [Path(p).name for p in remaining] == ["mid.txt", "new.txt"]


# -- queue: coalescing ------------------------------------------------------


def test_repeated_events_for_one_path_collapse_into_a_single_write(clock):
    queue = _queue(clock)

    for _ in range(100):
        queue.submit(WriteKind.INDEX, r"C:\Docs\busy.txt")

    assert len(queue) == 1
    assert len(_drain(queue)) == 1


def test_coalescing_is_case_insensitive_on_windows_paths(clock):
    queue = _queue(clock)

    queue.submit(WriteKind.INDEX, r"C:\Docs\Report.txt")
    queue.submit(WriteKind.INDEX, r"c:\docs\report.txt")

    assert len(queue) == 1


def test_distinct_paths_are_not_coalesced(clock):
    queue = _queue(clock)

    queue.submit(WriteKind.INDEX, r"C:\Docs\a.txt")
    queue.submit(WriteKind.INDEX, r"C:\Docs\b.txt")

    assert len(queue) == 2


def test_the_newest_event_for_a_path_wins(clock):
    """A file created then deleted is a removal, not an index of a missing file."""
    queue = _queue(clock)

    queue.submit(WriteKind.INDEX, r"C:\Docs\gone.txt")
    queue.submit(WriteKind.REMOVE, r"C:\Docs\gone.txt")

    assert [kind for kind, _path in _drain(queue)] == [WriteKind.REMOVE]


def test_a_recreated_file_is_indexed_rather_than_removed(clock):
    queue = _queue(clock)

    queue.submit(WriteKind.REMOVE, r"C:\Docs\back.txt")
    queue.submit(WriteKind.INDEX, r"C:\Docs\back.txt")

    assert [kind for kind, _path in _drain(queue)] == [WriteKind.INDEX]


def test_debounce_delays_a_write_without_dropping_it(clock):
    queue = _queue(clock, debounce_seconds=0.5)
    queue.submit(WriteKind.INDEX, r"C:\Docs\slow.txt")

    assert queue.pop_due(timeout=0) is None

    clock.advance(0.5)
    item = queue.pop_due(timeout=0)

    assert item is not None and item.path.name == "slow.txt"


def test_a_continuously_rewritten_file_does_not_block_the_queue(clock):
    """Its due time moves back, and so does its position — others still drain."""
    queue = _queue(clock, debounce_seconds=0.5)

    queue.submit(WriteKind.INDEX, r"C:\Docs\churning.txt")
    clock.advance(0.4)
    queue.submit(WriteKind.INDEX, r"C:\Docs\churning.txt")
    queue.submit(WriteKind.INDEX, r"C:\Docs\settled.txt")
    clock.advance(0.5)

    drained = [Path(path).name for _kind, path in _drain(queue)]
    assert drained == ["churning.txt", "settled.txt"]


# -- move and delete ordering ----------------------------------------------


def test_a_move_removes_the_source_before_indexing_the_destination(config, clock):
    queue = _queue(clock)
    handler = _WatchEventHandler(config, queue)

    handler.on_moved(FileMovedEvent(src_path=r"C:\Docs\old.md", dest_path=r"C:\Docs\new.md"))

    kinds = [(kind, Path(path).name) for kind, path in _drain(queue)]
    assert kinds == [(WriteKind.REMOVE, "old.md"), (WriteKind.INDEX, "new.md")]


def test_a_delete_after_a_move_still_removes_the_destination(config, clock):
    queue = _queue(clock)
    handler = _WatchEventHandler(config, queue)

    handler.on_moved(FileMovedEvent(src_path=r"C:\Docs\a.md", dest_path=r"C:\Docs\b.md"))
    handler.on_deleted(FileDeletedEvent(src_path=r"C:\Docs\b.md"))

    kinds = [(kind, Path(path).name) for kind, path in _drain(queue)]
    assert kinds == [(WriteKind.REMOVE, "a.md"), (WriteKind.REMOVE, "b.md")]


def test_a_deletion_is_queued_even_for_a_now_excluded_path(config, clock):
    """A path that became excluded after indexing still needs its records gone."""
    config.excluded_patterns = ["Docs"]
    queue = _queue(clock)
    handler = _WatchEventHandler(config, queue)

    handler.on_deleted(FileDeletedEvent(src_path=r"C:\Docs\stale.md"))
    handler.on_created(FileCreatedEvent(src_path=r"C:\Docs\fresh.md"))

    kinds = [(kind, Path(path).name) for kind, path in _drain(queue)]
    assert kinds == [(WriteKind.REMOVE, "stale.md")]


# -- handler filtering ------------------------------------------------------


def test_unsupported_extensions_are_never_queued(config, clock):
    queue = _queue(clock)
    handler = _WatchEventHandler(config, queue)

    handler.on_modified(FileModifiedEvent(src_path=r"C:\Docs\test.py"))
    handler.on_modified(FileModifiedEvent(src_path=r"C:\Docs\test.exe"))

    assert [Path(path).name for _kind, path in _drain(queue)] == ["test.py"]


def test_directory_events_are_ignored(config, clock):
    queue = _queue(clock)
    handler = _WatchEventHandler(config, queue)

    event = FileModifiedEvent(src_path=r"C:\Docs\subdir")
    event.is_directory = True
    handler.on_modified(event)

    assert len(queue) == 0


def test_the_handler_does_no_indexing_itself(config, clock):
    """It is a producer only: one consumer owns every write."""
    queue = _queue(clock)
    engine = MagicMock()
    handler = _WatchEventHandler(config, queue)

    handler.on_created(FileCreatedEvent(src_path=r"C:\Docs\new.md"))

    engine.index_file.assert_not_called()
    engine.remove_file.assert_not_called()


# -- the serialized writer --------------------------------------------------


def test_one_consumer_applies_queued_writes_in_order(clock):
    queue = _queue(clock)
    engine = MagicMock()
    engine.index_file.return_value = True
    writer = SerializedWriter(engine, queue)

    queue.submit(WriteKind.REMOVE, r"C:\Docs\old.md")
    queue.submit(WriteKind.INDEX, r"C:\Docs\new.md")
    while writer.process_once(timeout=0):
        pass

    assert [Path(c.args[0]).name for c in engine.remove_file.call_args_list] == ["old.md"]
    assert [Path(c.args[0]).name for c in engine.index_file.call_args_list] == ["new.md"]


def test_a_burst_of_events_never_spawns_a_thread_per_event(config, clock):
    """The old handler started one thread per event; this is what replaced it."""
    queue = _queue(clock)
    engine = MagicMock()
    engine.index_file.return_value = True
    handler = _WatchEventHandler(config, queue)
    writer = SerializedWriter(engine, queue)

    before = threading.active_count()
    for index in range(200):
        handler.on_modified(FileModifiedEvent(src_path=rf"C:\Docs\file-{index}.md"))
    after_events = threading.active_count()

    writer.start()
    try:
        deadline = threading.Event()
        deadline.wait(0.5)
        peak = threading.active_count()
    finally:
        writer.stop(timeout=5)

    # Queueing spawns nothing, and draining adds exactly one consumer.
    assert after_events == before
    assert peak <= before + 1
    assert not writer.running


def test_a_failed_write_is_retried_and_then_given_up_on(clock):
    queue = _queue(clock)
    engine = MagicMock()
    engine.index_file.side_effect = PermissionError("file is locked")
    writer = SerializedWriter(engine, queue)

    queue.submit(WriteKind.INDEX, r"C:\Docs\locked.md")
    for _ in range(6):
        clock.advance(2.0)
        writer.process_once(timeout=0)

    # Bounded retries, then the path is dropped rather than retried forever.
    assert engine.index_file.call_count == 3
    assert len(queue) == 0


def test_a_newer_event_supersedes_a_pending_retry(clock):
    queue = _queue(clock)
    engine = MagicMock()
    engine.index_file.side_effect = OSError("busy")
    writer = SerializedWriter(engine, queue)

    queue.submit(WriteKind.INDEX, r"C:\Docs\churn.md")
    writer.process_once(timeout=0)
    queue.submit(WriteKind.REMOVE, r"C:\Docs\churn.md")

    assert [kind for kind, _path in queue.snapshot()] == [WriteKind.REMOVE]


@pytest.mark.skipif(
    sys.platform != "win32", reason="INDEX_LOCK uses msvcrt (Windows only)"
)
def test_every_watcher_write_takes_the_shared_writer_lock(tmp_haydar, tmp_path, clock):
    """Watcher writes must serialize with indexing, not bypass it."""
    from contextlib import contextmanager

    from haydar.indexer.engine import IndexingEngine

    folder = tmp_path / "corpus"
    folder.mkdir()
    target = folder / "note.txt"
    target.write_text("hello world", encoding="utf-8")
    doomed = folder / "gone.txt"
    doomed.write_text("bye", encoding="utf-8")

    cfg = HaydarConfig(folders=[str(folder)])
    cfg.excluded_patterns = []
    modes = []

    with patch("haydar.indexer.engine.VectorStore") as mock_class:
        mock_class.return_value = MagicMock()
        engine = IndexingEngine(cfg, allow_download=False)
        real_open = IndexingEngine._acquire_index_lock

        @contextmanager
        def recording_lock(self, *, blocking):
            modes.append(blocking)
            with real_open(self, blocking=blocking):
                yield

        queue = _queue(clock)
        writer = SerializedWriter(engine, queue)
        try:
            with patch.object(IndexingEngine, "_acquire_index_lock", recording_lock):
                queue.submit(WriteKind.INDEX, target)
                queue.submit(WriteKind.REMOVE, doomed)
                while writer.process_once(timeout=0):
                    pass
        finally:
            engine.close()

    # Both writes took the lock, and blocking so they queue rather than vanish.
    assert modes == [True, True]


# -- watcher lifecycle ------------------------------------------------------


def test_stopping_the_watcher_joins_the_observer_and_the_writer(config, tmp_path):
    folder = tmp_path / "watched"
    folder.mkdir()
    config.folders = [str(folder)]
    engine = MagicMock()
    watcher = FileWatcher(config, engine=engine)

    watcher.start(blocking=False)
    assert watcher.writer.running
    assert watcher.folders == (str(folder),)

    watcher.stop()

    assert not watcher.writer.running
    assert watcher.folders == ()
    engine.close.assert_called_once()


def test_the_watcher_records_the_folder_snapshot_it_started_against(config, tmp_path):
    present = tmp_path / "present"
    present.mkdir()
    config.folders = [str(present), str(tmp_path / "missing")]
    watcher = FileWatcher(config, engine=MagicMock())

    try:
        watcher.start(blocking=False)
        # A configured-but-absent folder is not silently claimed as watched.
        assert watcher.folders == (str(present),)
    finally:
        watcher.stop()


def test_watcher_close_releases_engine(config):
    engine = MagicMock()
    watcher = FileWatcher(config, engine=engine)

    watcher.close()
    engine.close.assert_called_once()

    watcher.close()
    assert engine.close.call_count == 2


# -- application sequencing -------------------------------------------------


class _StubEngine:
    """An engine whose runs complete immediately."""

    def __init__(self):
        self.calls = []

    def run_job(self, **kwargs):
        from haydar.indexer.engine import IndexSnapshot, JobOutcome

        self.calls.append(kwargs)
        return IndexSnapshot(
            run_id=kwargs.get("run_id", ""),
            kind=kwargs.get("kind"),
            outcome=JobOutcome.COMPLETE,
        )

    def close(self):
        pass


def _service(config, watcher, engine=None):
    engine = engine or _StubEngine()
    return ApplicationService(
        config,
        job_coordinator=IndexJobCoordinator(config, engine_factory=lambda _c: engine),
        watcher_factory=lambda _c: watcher,
    ), engine


def _ready(**kwargs):
    options = {
        "folders": [r"C:\Docs"],
        "folders_configured": True,
        "search_ready": True,
        "initial_index_state": "complete",
    }
    options.update(kwargs)
    return HaydarConfig(**options)


def test_starting_the_watcher_schedules_a_catch_up_scan(tmp_haydar):
    """Changes during the crawl-to-watch gap are found by an incremental pass."""
    from haydar.indexer.engine import JobKind

    watcher = MagicMock()
    service, engine = _service(_ready(), watcher)

    assert service.start_watcher_if_eligible()
    service.jobs.wait_for_terminal(timeout=5)

    watcher.start.assert_called_once_with(blocking=False)
    assert [call["kind"] for call in engine.calls] == [JobKind.INCREMENTAL]


def test_the_catch_up_never_regresses_a_completed_initial_crawl(tmp_haydar):
    config = _ready()
    watcher = MagicMock()
    service, _engine = _service(config, watcher)

    service.start_watcher_if_eligible()
    service.jobs.wait_for_terminal(timeout=5)

    assert config.initial_index_state == "complete"


def test_the_observer_starts_before_the_catch_up_so_no_new_gap_opens(tmp_haydar):
    """A scan that ran first would miss anything changed while it was running."""
    order = []
    watcher = MagicMock()
    watcher.start.side_effect = lambda **_kw: order.append("observer")

    class _OrderedEngine(_StubEngine):
        def run_job(self, **kwargs):
            order.append("catch_up")
            return super().run_job(**kwargs)

    service, _engine = _service(_ready(), watcher, engine=_OrderedEngine())
    service.start_watcher_if_eligible()
    service.jobs.wait_for_terminal(timeout=5)

    assert order == ["observer", "catch_up"]


def test_queue_overflow_is_wired_to_the_same_catch_up(tmp_haydar):
    watcher = MagicMock()
    service, engine = _service(_ready(), watcher)

    service.start_watcher_if_eligible()
    service.jobs.wait_for_terminal(timeout=5)

    watcher.set_overflow_callback.assert_called_once()
    handler = watcher.set_overflow_callback.call_args.args[0]
    handler()
    service.jobs.wait_for_terminal(timeout=5)

    from haydar.indexer.engine import JobKind

    assert [call["kind"] for call in engine.calls] == [
        JobKind.INCREMENTAL,
        JobKind.INCREMENTAL,
    ]


@pytest.mark.parametrize("state", ["not_started", "running", "paused"])
def test_the_watcher_does_not_start_before_a_safe_terminal_state(tmp_haydar, state):
    watcher = MagicMock()
    service, engine = _service(_ready(initial_index_state=state), watcher)

    assert service.start_watcher_if_eligible() is False
    watcher.start.assert_not_called()
    # And no catch-up either: it would race the crawl for the writer lock.
    assert engine.calls == []


def test_a_folder_change_stops_joins_reconciles_and_restarts(tmp_haydar):
    """Order matters: the old observer must not write against the old snapshot."""
    from haydar.indexer.engine import JobKind

    config = _ready()
    watcher = MagicMock()
    order = []
    watcher.stop.side_effect = lambda: order.append("stop_watcher")

    class _OrderedEngine(_StubEngine):
        def run_job(self, **kwargs):
            order.append(f"run:{kwargs.get('kind').value}")
            return super().run_job(**kwargs)

    service, engine = _service(config, watcher, engine=_OrderedEngine())
    service.start_watcher_if_eligible()
    service.jobs.wait_for_terminal(timeout=5)
    order.clear()

    service.apply_folder_change([r"C:\Other"])
    service.jobs.wait_for_terminal(timeout=5)

    assert order[0] == "stop_watcher"
    assert order[-1] == f"run:{JobKind.INITIAL.value}"
    assert config.folders == [r"C:\Other"]
    # Completion was invalidated, so the new folder set gets a real crawl.
    assert engine.calls[-1]["kind"] is JobKind.INITIAL
    assert service.watcher_running is False


def test_the_watcher_restarts_against_the_new_folder_snapshot(tmp_haydar):
    config = _ready()
    watchers = []

    def factory(cfg):
        made = MagicMock()
        made.folders = tuple(cfg.folders)
        watchers.append(made)
        return made

    service = ApplicationService(
        config,
        job_coordinator=IndexJobCoordinator(
            config, engine_factory=lambda _c: _StubEngine()
        ),
        watcher_factory=factory,
    )

    service.start_watcher_if_eligible()
    service.jobs.wait_for_terminal(timeout=5)
    service.apply_folder_change([r"C:\Other"])
    service.jobs.wait_for_terminal(timeout=5)
    assert service.start_watcher_if_eligible()
    service.jobs.wait_for_terminal(timeout=5)

    assert len(watchers) == 2
    assert watchers[0].folders == (r"C:\Docs",)
    assert watchers[1].folders == (r"C:\Other",)


def test_locked_hash_is_retried_then_succeeds(tmp_path, config, clock, monkeypatch):
    from haydar.indexer.engine import IndexingEngine

    config.folders = [str(tmp_path)]
    doc = tmp_path / "retry.txt"
    doc.write_text("eventual content")
    with IndexingEngine(config, store=MagicMock()) as engine:
        queue = _queue(clock)
        writer = SerializedWriter(engine, queue)
        original = engine._compute_hash
        monkeypatch.setattr(engine, "_compute_hash", MagicMock(side_effect=PermissionError()))
        queue.submit(WriteKind.INDEX, doc)
        writer.process_once()
        assert writer.failed == 1 and writer.processed == 0 and len(queue) == 1
        monkeypatch.setattr(engine, "_compute_hash", original)
        clock.advance(2)
        writer.process_once()
        assert writer.processed == 1
        assert engine.cache.get(str(doc))["chunk_count"] == 1


def test_busy_catch_up_coalesces_one_followup(config):
    from haydar.indexer.engine import IndexSnapshot, JobOutcome

    started = threading.Event()
    resume = threading.Event()
    finished = threading.Event()
    calls = []

    def run(**kwargs):
        calls.append(kwargs["authoritative"])
        started.set()
        assert resume.wait(5)
        return IndexSnapshot(outcome=JobOutcome.COMPLETE)

    engine = MagicMock()
    engine.run_job.side_effect = run
    jobs = IndexJobCoordinator(config, engine_factory=lambda cfg: engine)
    jobs.subscribe(lambda s: finished.set() if len(calls) == 2 and not jobs.is_running else None)
    jobs.catch_up()
    assert started.wait(5)
    for _ in range(10):
        jobs.catch_up()
    resume.set()
    assert finished.wait(5)
    assert calls == [True, True]


def test_real_watcher_replace_rename_delete_and_overflow(tmp_path, config):
    import time

    from haydar.indexer.engine import IndexingEngine

    def eventually(predicate):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        assert predicate()

    folder = tmp_path / "watched"
    folder.mkdir()
    config.folders = [str(folder)]
    config.initial_index_state = "complete"
    store = MagicMock()
    engine = IndexingEngine(config, store=store)
    scans = threading.Event()
    watcher = FileWatcher(config, engine=engine)
    watcher.set_overflow_callback(scans.set)
    watcher.start(blocking=False)
    try:
        doc = folder / "created.txt"
        doc.write_text("created")
        eventually(lambda: engine.cache.get(str(doc)))
        replacement = tmp_path / "temp.txt"
        replacement.write_text("replaced body")
        replacement.replace(doc)
        eventually(lambda: store.add_documents.call_args.kwargs["documents"] == ["replaced body"])
        renamed = doc.rename(folder / "renamed.txt")
        eventually(lambda: not engine.cache.get(str(doc)) and engine.cache.get(str(renamed)))
        renamed.unlink()
        eventually(lambda: not engine.cache.get(str(renamed)))
        # Keep the consumer debounced so the real observer crosses capacity.
        from haydar.indexer.engine import JobKind, JobOutcome

        watcher.queue.debounce_seconds = 120
        scans.clear()
        for i in range(2100):
            (folder / f"{i}.txt").write_text(f"file number {i}")
        eventually(lambda: watcher.queue.dropped > 0)
        assert scans.wait(5)
        result = engine.run_job(kind=JobKind.INCREMENTAL, authoritative=True)
        assert result.outcome is JobOutcome.COMPLETE
        expected = {str(p): p.read_text() for p in folder.glob("*.txt")}
        assert engine.cache.get_all_filepaths() == set(expected)
        actual = {
            meta["file_path"]: text
            for call in store.add_documents.call_args_list
            for meta, text in zip(call.kwargs["metadatas"], call.kwargs["documents"], strict=True)
            if meta["file_path"] in expected
        }
        assert actual == expected
    finally:
        watcher.stop()


def test_real_observer_attaches_when_root_returns(tmp_path, config, monkeypatch):
    folder = tmp_path / "offline"
    config.folders = [str(folder)]
    scan = threading.Event()
    indexed = threading.Event()
    engine = MagicMock()
    engine.index_file.side_effect = lambda *a, **kw: indexed.set() or True
    watcher = FileWatcher(config, engine=engine)
    watcher.set_overflow_callback(scan.set)
    watcher.start(blocking=False)
    try:
        assert not watcher.folders
        folder.mkdir()
        assert scan.wait(6)
        (folder / "returned.txt").write_text("online again")
        assert indexed.wait(6)
        # A wall-clock gap simulates wake from sleep even when roots look unchanged.
        import time
        from types import SimpleNamespace

        previous = watcher._observer
        scan.clear()
        monkeypatch.setattr("haydar.indexer.watcher.time",
                            SimpleNamespace(time=lambda: time.time() + 90))
        assert scan.wait(6)
        assert watcher._observer is not previous
        assert not previous.is_alive()
    finally:
        watcher.stop()


def test_cleanup_failure_publishes_one_failed_terminal(config):
    from haydar.indexer.engine import IndexSnapshot, JobOutcome

    engine = MagicMock()
    engine.run_job.return_value = IndexSnapshot(outcome=JobOutcome.COMPLETE)
    engine.close.side_effect = OSError("cleanup failed")
    jobs = IndexJobCoordinator(config, engine_factory=lambda cfg: engine)
    published = []
    jobs.subscribe(lambda snapshot: published.append((snapshot.outcome, jobs.is_running)))
    jobs.start_initial()
    assert jobs.wait_for_terminal(5)
    assert published == [(JobOutcome.FAILED, False)]
    assert config.initial_index_state == "failed"


# -- Phase I.3 regression tests ---------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="WindowsApiObserver filter is Windows-only")
def test_windows_observer_excludes_last_access_and_preserves_other_flags():
    from watchdog.observers.winapi import (
        FILE_NOTIFY_CHANGE_ATTRIBUTES,
        FILE_NOTIFY_CHANGE_CREATION,
        FILE_NOTIFY_CHANGE_DIR_NAME,
        FILE_NOTIFY_CHANGE_FILE_NAME,
        FILE_NOTIFY_CHANGE_LAST_ACCESS,
        FILE_NOTIFY_CHANGE_LAST_WRITE,
        FILE_NOTIFY_CHANGE_SECURITY,
        FILE_NOTIFY_CHANGE_SIZE,
    )

    from haydar.indexer.watcher import create_observer

    observer = create_observer()
    mask = observer._emitter_kwargs["notify_filter"]
    assert not (mask & FILE_NOTIFY_CHANGE_LAST_ACCESS)
    for required in (
        FILE_NOTIFY_CHANGE_LAST_WRITE,
        FILE_NOTIFY_CHANGE_FILE_NAME,
        FILE_NOTIFY_CHANGE_DIR_NAME,
        FILE_NOTIFY_CHANGE_CREATION,
        FILE_NOTIFY_CHANGE_SIZE,
        FILE_NOTIFY_CHANGE_ATTRIBUTES,
        FILE_NOTIFY_CHANGE_SECURITY,
    ):
        assert mask & required


def test_non_windows_observer_factory_uses_default_observer(monkeypatch):
    import haydar.indexer.watcher as watcher_module

    sentinel = object()
    monkeypatch.setattr(watcher_module.sys, "platform", "linux")
    monkeypatch.setattr(watcher_module, "Observer", lambda: sentinel)

    assert watcher_module.create_observer() is sentinel


def test_overflow_logs_are_aggregated_instead_of_one_per_dropped_event(clock, caplog):
    import logging

    overflows = []
    queue = _queue(clock, capacity=2048, on_overflow=lambda: overflows.append(1))
    with caplog.at_level(logging.WARNING, logger="haydar.indexer.watcher"):
        for index in range(10_000):
            queue.submit(WriteKind.INDEX, rf"C:\Docs\file-{index}.txt")
        _drain(queue)

    assert len(queue) == 0
    assert queue.dropped == 7952
    assert queue.overflow_events == 1
    assert overflows == [1]
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    # Burst-start warning + drain summary warning, never 7,952 individual lines.
    assert len(warnings) <= 2
    assert "7951" in warnings[-1].message or "7952" in warnings[-1].message


def test_os_events_lost_notification_coalesces_and_requests_scan(config, clock):
    from watchdog.events import EventsLostEvent

    scans = []
    queue = _queue(clock, capacity=8, on_overflow=lambda: scans.append(1))
    handler = _WatchEventHandler(config, queue)

    handler.on_events_lost(EventsLostEvent(src_path=r"C:\Docs", is_directory=True))
    handler.on_events_lost(EventsLostEvent(src_path=r"C:\Docs", is_directory=True))

    diag = queue.diagnostics()
    assert diag["os_overflows"] == 2
    assert diag["overflow_bursts"] == 1
    assert len(scans) == 2


def test_unchanged_file_is_not_reembedded_by_watcher_index_file(tmp_path, config):
    import os

    from haydar.indexer.engine import IndexingEngine, WriteOutcome

    folder = tmp_path / "docs"
    folder.mkdir()
    doc = folder / "same.txt"
    doc.write_text("unchanged body text", encoding="utf-8")
    config.folders = [str(folder)]
    store = MagicMock()

    with IndexingEngine(config, store=store) as engine:
        first = engine.index_file(doc)
        assert first is WriteOutcome.APPLIED
        assert store.add_documents.call_count == 1

        # Touch mtime without changing content.
        stat = doc.stat()
        os.utime(doc, (stat.st_atime, stat.st_mtime + 10.0))

        second = engine.index_file(doc)
        assert second is WriteOutcome.APPLIED
        # No delete or re-embed when content hash matches cache.
        assert store.add_documents.call_count == 1
        assert store.delete_by_filepath.call_count == 1
        assert engine.cache.get(str(doc))["mtime"] == pytest.approx(stat.st_mtime + 10.0)


def test_reconcile_preserves_live_allowed_file_recreated_after_discovery(tmp_path, config):
    from haydar.indexer.engine import IndexingEngine, IndexSnapshot

    folder = tmp_path / "docs"
    folder.mkdir()
    live = folder / "recreated.txt"
    live.write_text("still here", encoding="utf-8")
    gone = folder / "deleted.txt"
    config.folders = [str(folder)]
    store = MagicMock()

    with IndexingEngine(config, store=store) as engine:
        gen1 = engine.cache.next_generation()
        engine.cache.set(str(live), 1.0, 10, "a" * 64, 1, generation=gen1)
        engine.cache.set(str(gone), 1.0, 10, "b" * 64, 1, generation=gen1)

        gen2 = engine.cache.next_generation()
        snap = IndexSnapshot(covered_roots=(str(folder),))
        engine._reconcile(gen2, snap)

        assert engine.cache.get(str(live)) is not None
        assert engine.cache.get(str(gone)) is None
        assert snap.deleted == 1


@pytest.mark.skipif(sys.platform != "win32", reason="WindowsApiObserver filter is Windows-only")
def test_read_sweep_10000_unchanged_files_and_single_edit(tmp_path, config):
    import time

    from watchdog.observers.winapi import FILE_NOTIFY_CHANGE_LAST_ACCESS

    from haydar.indexer.engine import IndexingEngine

    folder = tmp_path / "sweep"
    folder.mkdir()
    for i in range(10_000):
        (folder / f"f{i}.txt").write_bytes(b"static")

    config.folders = [str(folder)]
    config.initial_index_state = "complete"
    store = MagicMock()
    engine = IndexingEngine(config, store=store)
    watcher = FileWatcher(config, engine=engine)
    watcher.start(blocking=False)
    try:
        # Read every unchanged file while the watcher is live.
        for entry in folder.iterdir():
            _ = entry.read_bytes()
        time.sleep(0.75)

        diag = watcher.diagnostics()
        assert diag["dropped_events"] == 0
        assert diag["os_overflows"] == 0
        assert not (diag["notify_filter"] & FILE_NOTIFY_CHANGE_LAST_ACCESS)
        assert store.add_documents.call_count == 0

        # Modify a single file during/after the sweep and verify it IS indexed.
        target = folder / "f42.txt"
        target.write_text("updated during sweep", encoding="utf-8")
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and not engine.cache.get(str(target)):
            time.sleep(0.05)
        assert engine.cache.get(str(target)) is not None
        assert store.add_documents.call_args.kwargs["documents"] == ["updated during sweep"]
    finally:
        watcher.stop()
        assert not watcher.writer.running
        assert watcher._observer is None
        assert not watcher._monitor.is_alive()


@pytest.mark.skipif(sys.platform != "win32", reason="WindowsApiObserver filter is Windows-only")
def test_sleep_reconnect_restores_notify_filter(tmp_path, config, monkeypatch):
    import time
    from types import SimpleNamespace

    from watchdog.observers.winapi import FILE_NOTIFY_CHANGE_LAST_ACCESS

    folder = tmp_path / "reconnect"
    folder.mkdir()
    config.folders = [str(folder)]
    scan = threading.Event()
    watcher = FileWatcher(config, engine=MagicMock())
    watcher.set_overflow_callback(scan.set)
    watcher.start(blocking=False)
    try:
        previous = watcher._observer
        assert not (previous._emitter_kwargs["notify_filter"] & FILE_NOTIFY_CHANGE_LAST_ACCESS)
        monkeypatch.setattr(
            "haydar.indexer.watcher.time",
            SimpleNamespace(time=lambda: time.time() + 90),
        )
        assert scan.wait(6)
        current = watcher._observer
        assert current is not previous
        assert not (current._emitter_kwargs["notify_filter"] & FILE_NOTIFY_CHANGE_LAST_ACCESS)
        assert not previous.is_alive()
    finally:
        watcher.stop()


def test_10000_genuine_file_changes_converge_with_bounded_queue(tmp_path, config):
    import time

    from haydar.indexer.engine import IndexingEngine, JobKind, JobOutcome

    folder = tmp_path / "burst"
    folder.mkdir()
    config.folders = [str(folder)]
    config.initial_index_state = "complete"
    store = MagicMock()
    engine = IndexingEngine(config, store=store)
    scans = threading.Event()
    watcher = FileWatcher(config, engine=engine, queue_capacity=2048)
    watcher.set_overflow_callback(scans.set)
    watcher.start(blocking=False)
    try:
        watcher.queue.debounce_seconds = 120
        for i in range(10_000):
            (folder / f"b{i}.txt").write_text(f"payload-{i}", encoding="utf-8")

        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and watcher.queue.dropped == 0 and watcher.queue.os_overflows == 0:
            time.sleep(0.05)

        assert len(watcher.queue) <= 2048
        assert scans.wait(5)
        result = engine.run_job(kind=JobKind.INCREMENTAL, authoritative=True)
        assert result.outcome is JobOutcome.COMPLETE
        expected_paths = {str(p) for p in folder.glob("*.txt")}
        assert len(expected_paths) == 10_000
        assert engine.cache.get_all_filepaths() == expected_paths
    finally:
        watcher.stop()
        assert not watcher.writer.running
        assert watcher._observer is None
        assert not watcher._monitor.is_alive()
