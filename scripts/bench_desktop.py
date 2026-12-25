"""Fresh-process CPU benchmark for a disposable Windows desktop profile."""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

TOPICS = (
    "orchard harvest",
    "bridge repairs",
    "annual rainfall",
    "school timetable",
    "wind turbine",
    "forest trail",
    "shipping costs",
    "computer graphics",
    "violin recital",
    "bicycle workshop",
)

EDIT_DEADLINE_SECONDS = 60.0
EDIT_POLL_SECONDS = 0.5
DEFAULT_IDLE_SETTLE_SECONDS = 15.0
IDLE_CPU_SAMPLE_MS = 3000

# Proposed initial investigation thresholds (calibrated after full endurance run).
RSS_GROWTH_THRESHOLD_MIB_PER_HOUR = 10.0
NORMALIZED_CPU_THRESHOLD_PERCENT = 2.0


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def artifact_paths(output_dir: Path, run_id: str) -> dict[str, Path]:
    """Return durable artifact paths outside the temporary profile."""
    return {
        "partial": output_dir / f"{run_id}.partial.json",
        "events": output_dir / f"{run_id}.events.log",
        "failure": output_dir / f"{run_id}.failure.json",
        "final": output_dir / f"{run_id}.json",
    }


def atomic_write_json(path: Path, payload: Any, *, indent: int | None = None) -> Path:
    """Atomically write JSON so interrupted writes preserve the prior file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    tmp_path = Path(tmp_name)
    try:
        data = (json.dumps(payload, indent=indent) + "\n").encode("utf8")
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return path


def append_event(events_path: Path, event: str, **fields: Any) -> None:
    """Append one timestamped structured line to the durable events log."""
    events_path.parent.mkdir(parents=True, exist_ok=True)
    record = {"ts": _utc_now(), "event": event, **fields}
    with events_path.open("a", encoding="utf8") as stream:
        stream.write(json.dumps(record) + "\n")
        stream.flush()


def _linear_slope_per_hour(xs_seconds: list[float], ys_bytes: list[float]) -> float:
    """Compute ordinary least-squares slope in MiB/hour."""
    if len(xs_seconds) < 2:
        return 0.0
    xs = [x / 3600.0 for x in xs_seconds]
    ys = [y / (1024.0 * 1024.0) for y in ys_bytes]
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom <= 0.0:
        return 0.0
    return sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True)) / denom


def _window_medians(samples: list[dict[str, Any]]) -> dict[str, float | int | None]:
    if not samples:
        return {
            "count": 0,
            "rss_bytes": None,
            "disk_bytes": None,
            "cpu_percent": None,
            "cpu_normalized_percent": None,
        }
    return {
        "count": len(samples),
        "rss_bytes": float(statistics.median(s["rss"] for s in samples)),
        "disk_bytes": float(statistics.median(s["disk"] for s in samples)),
        "cpu_percent": float(statistics.median(s["cpu"] for s in samples)),
        "cpu_normalized_percent": float(
            statistics.median(s.get("cpu_normalized", 0.0) for s in samples)
        ),
    }


def compute_resource_summary(
    growth: list[dict[str, Any]],
    *,
    logical_cpus: int,
    idle_cpu_normalized_percent: float | None = None,
    unexpected_watcher_drops: int = 0,
    missed_scheduled_edits: int = 0,
    unhandled_exceptions: int = 0,
    stuck_processes_after_shutdown: int = 0,
) -> dict[str, Any]:
    """Summarize growth trends, first/final window medians, and thresholds."""
    cpus = max(1, int(logical_cpus or 1))
    total_seconds = growth[-1]["seconds"] if growth else 0.0
    if total_seconds >= 7200.0:
        window_seconds = 3600.0
        window_label = "hour"
        first_window = [s for s in growth if s["seconds"] <= window_seconds]
        final_window = [
            s for s in growth if s["seconds"] >= total_seconds - window_seconds
        ]
    elif growth:
        half = max(1, len(growth) // 2)
        first_window = growth[:half]
        final_window = growth[-half:]
        window_seconds = total_seconds / 2.0
        window_label = "half_run"
    else:
        first_window = []
        final_window = []
        window_seconds = 0.0
        window_label = "none"

    # Drop the very first sample as warm-up when enough samples exist.
    trend_samples = growth[1:] if len(growth) >= 3 else growth
    xs = [float(s["seconds"]) for s in trend_samples]
    rss_slope = _linear_slope_per_hour(xs, [float(s["rss"]) for s in trend_samples])
    disk_slope = _linear_slope_per_hour(xs, [float(s["disk"]) for s in trend_samples])

    by_phase: dict[str, list[dict[str, Any]]] = {}
    for sample in growth:
        phase = str(sample.get("phase") or "idle")
        by_phase.setdefault(phase, []).append(sample)

    effective_idle_norm = idle_cpu_normalized_percent
    if effective_idle_norm is None and growth:
        idle_samples = by_phase.get("idle") or growth
        effective_idle_norm = float(
            statistics.median(
                s.get("cpu_normalized", s["cpu"] / cpus) for s in idle_samples
            )
        )

    thresholds = {
        "sustained_rss_growth_mib_per_hour": {
            "value": rss_slope,
            "threshold": RSS_GROWTH_THRESHOLD_MIB_PER_HOUR,
            "triggered": rss_slope > RSS_GROWTH_THRESHOLD_MIB_PER_HOUR,
        },
        "steady_state_normalized_cpu_percent": {
            "value": effective_idle_norm,
            "threshold": NORMALIZED_CPU_THRESHOLD_PERCENT,
            "triggered": (
                effective_idle_norm is not None
                and effective_idle_norm > NORMALIZED_CPU_THRESHOLD_PERCENT
            ),
        },
        "unexpected_watcher_drops": {
            "value": unexpected_watcher_drops,
            "threshold": 0,
            "triggered": unexpected_watcher_drops > 0,
        },
        "missed_scheduled_edits": {
            "value": missed_scheduled_edits,
            "threshold": 0,
            "triggered": missed_scheduled_edits > 0,
        },
        "unhandled_exceptions": {
            "value": unhandled_exceptions,
            "threshold": 0,
            "triggered": unhandled_exceptions > 0,
        },
        "stuck_processes_after_shutdown": {
            "value": stuck_processes_after_shutdown,
            "threshold": 0,
            "triggered": stuck_processes_after_shutdown > 0,
        },
    }
    return {
        "sample_count": len(growth),
        "elapsed_seconds": total_seconds,
        "logical_cpus": cpus,
        "window_label": window_label,
        "window_seconds": window_seconds,
        "first_window_median": _window_medians(first_window),
        "final_window_median": _window_medians(final_window),
        "rss_growth_mib_per_hour": rss_slope,
        "disk_growth_mib_per_hour": disk_slope,
        "phase_medians": {
            phase: _window_medians(items) for phase, items in by_phase.items()
        },
        "thresholds": thresholds,
    }


def record_failure(
    paths: dict[str, Path],
    report: dict[str, Any] | None,
    *,
    stage: str,
    exc: BaseException,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist failure record and mark partial checkpoint as failed."""
    payload: dict[str, Any] = {
        "status": "failed",
        "stage": stage,
        "failed_at_utc": _utc_now(),
        "error_type": type(exc).__name__,
        "error": str(exc),
        "traceback": traceback.format_exc(),
    }
    if extra:
        payload.update(extra)
    if report is not None:
        report["status"] = "failed"
        report["updated_at_utc"] = _utc_now()
        report["error"] = payload["error"]
        desktop = report.get("desktop")
        if isinstance(desktop, dict):
            payload.setdefault("elapsed_seconds", desktop.get("elapsed_seconds"))
            payload.setdefault("completion_percent", desktop.get("completion_percent"))
            payload.setdefault("sample_count", len(desktop.get("growth", [])))
        atomic_write_json(paths["partial"], report)
    atomic_write_json(paths["failure"], payload, indent=2)
    append_event(
        paths["events"],
        "failure",
        stage=stage,
        error_type=payload["error_type"],
        error=payload["error"],
    )
    return payload


def _attach_events_log_handler(events_path: Path) -> logging.Handler:
    events_path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(events_path, encoding="utf8")
    handler.setLevel(logging.INFO)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    for name in ("haydar.indexer.watcher", "haydar.indexer.jobs", "haydar.indexer.engine"):
        logging.getLogger(name).addHandler(handler)
    return handler


def _detach_events_log_handler(handler: logging.Handler) -> None:
    for name in ("haydar.indexer.watcher", "haydar.indexer.jobs", "haydar.indexer.engine"):
        logging.getLogger(name).removeHandler(handler)
    handler.close()


def _load_report(paths: dict[str, Path]) -> dict[str, Any]:
    return json.loads(paths["partial"].read_text(encoding="utf8"))


def corpus(root: Path, count: int) -> None:
    """Each smaller corpus is an exact prefix of the next."""
    root.mkdir()
    for i in range(count):
        topic = TOPICS[i % len(TOPICS)]
        folder = root / f"set-{i // 100:03}"
        folder.mkdir(exist_ok=True)
        ext, text = (
            (
                "txt",
                f"Meeting on {topic}. The team reviewed the schedule for project {i}.",
            ),
            (
                "md",
                f"# {topic}\n\nMonthly review {i} with supporting research and budget notes.",
            ),
            ("csv", f"subject,cost,quarter\n{topic},{i},Q3"),
            ("py", f"# {topic}\nrecord_id = {i}"),
            ("json", json.dumps(dict(title=topic, entry=i))),
        )[(i // 10) % 5]
        (folder / f"{i}.{ext}").write_text(text, encoding="utf8")


def index(home: Path, root: Path, output_dir: Path, run_id: str) -> None:
    from bench_index import corpus_stats, machine_metadata, run_once

    from haydar.config import HaydarConfig

    paths = artifact_paths(output_dir, run_id)
    append_event(paths["events"], "stage_start", stage="index", run_id=run_id)
    report: dict[str, Any] = {
        "status": "running",
        "run_id": run_id,
        "started_at_utc": _utc_now(),
        "updated_at_utc": _utc_now(),
        "stage": "index",
    }
    atomic_write_json(paths["partial"], report)
    try:
        config = HaydarConfig(
            folders=[str(root)],
            excluded_patterns=[],
            folders_configured=True,
            update_check_interval_hours=0,
        )
        config.ensure_dirs()
        count, size = corpus_stats(root)
        result = run_once(
            run_number=1,
            store_mode="real",
            corpus=root,
            total_bytes=size,
            config=config,
            queries=TOPICS,
            data_dir=home,
        )
        config.search_ready = True
        config.initial_index_state = "complete"
        config.save()
        report.update(
            machine=machine_metadata(),
            files=count,
            corpus_bytes=size,
            mix={
                ext: len(list(root.rglob("*." + ext)))
                for ext in ("txt", "md", "csv", "py", "json")
            },
            index=vars(result),
            updated_at_utc=_utc_now(),
        )
        atomic_write_json(paths["partial"], report)
        append_event(
            paths["events"],
            "stage_complete",
            stage="index",
            files=count,
            wall_time_seconds=result.wall_time_seconds,
        )
    except BaseException as exc:
        record_failure(paths, report, stage="index", exc=exc)
        raise


def desktop(
    home: Path,
    root: Path,
    output_dir: Path,
    run_id: str,
    samples: int,
    hours: float,
    idle_settle_seconds: float,
) -> None:
    import psutil
    from bench_index import directory_size, percentile
    from PySide6.QtCore import QEvent, QEventLoop, QObject, QTimer
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from haydar.config import HaydarConfig
    from haydar.indexer.engine import IndexingEngine, JobControl, JobOutcome
    from haydar.ui.application import GuiApplicationController
    from haydar.ui.results import ResultItem

    paths = artifact_paths(output_dir, run_id)
    log_handler = _attach_events_log_handler(paths["events"])
    append_event(
        paths["events"],
        "stage_start",
        stage="desktop",
        run_id=run_id,
        samples=samples,
        hours=hours,
        idle_settle_seconds=idle_settle_seconds,
    )

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    config = HaydarConfig.load()
    controller = GuiApplicationController(app, config)
    report = _load_report(paths)
    logical_cpus = max(1, os.cpu_count() or 1)
    target_seconds = hours * 3600.0
    report["status"] = "running"
    report["stage"] = "desktop"
    report["updated_at_utc"] = _utc_now()
    metrics: dict[str, Any] = {
        "platform": app.platformName(),
        "samples": samples,
        "logical_cpus": logical_cpus,
        "target_seconds": target_seconds,
        "elapsed_seconds": 0.0,
        "completion_percent": 0.0,
        "edit_deadline_seconds": EDIT_DEADLINE_SECONDS,
        "missed_scheduled_edits": 0,
        "unhandled_exceptions": 0,
        "growth": [],
        "resources": {},
    }
    report["desktop"] = metrics
    atomic_write_json(paths["partial"], report)

    proc = psutil.Process()
    clock = time.perf_counter
    missed_edits = 0
    unhandled_exceptions = 0
    failed = False

    def idle(ms: int) -> None:
        loop = QEventLoop()
        QTimer.singleShot(ms, loop.quit)
        loop.exec()

    def wait(predicate, timeout: float = 90.0) -> None:
        end = clock() + timeout
        while not predicate():
            if clock() > end:
                raise TimeoutError(
                    f"Desktop benchmark stalled at {window.status_label.text()}"
                )
            idle(5)

    def checkpoint() -> None:
        report["updated_at_utc"] = _utc_now()
        atomic_write_json(paths["partial"], report)

    class Paint(QObject):
        painted = None

        def eventFilter(self, obj, event):
            if (
                event.type() == QEvent.Paint
                and isinstance(obj, ResultItem)
                and self.painted is None
                and window._results_current
                and obj.isVisible()
                and window.results_list.items
                and obj == window.results_list.items[0]
            ):
                self.painted = clock()
            return False

    def capture_resource_snapshot(phase: str, *, cpu_raw: float) -> dict[str, Any]:
        watcher_diag = controller.service.watcher_diagnostics()
        indexing_diag = controller.service.indexing_diagnostics()
        return {
            "phase": phase,
            "captured_at_utc": _utc_now(),
            "cpu_percent": cpu_raw,
            "cpu_normalized_percent": cpu_raw / logical_cpus,
            "rss_bytes": proc.memory_info().rss,
            "index_bytes": directory_size(home / "db"),
            "watcher": watcher_diag,
            "indexing": indexing_diag,
        }

    try:
        controller.start()
        window = controller.search_window
        wait(lambda: window.search_input.hasFocus())
        metrics["cold_focus_ms"] = (
            clock() - float(os.environ["HAYDAR_BENCH_START"])
        ) * 1000
        observer = Paint()
        app.installEventFilter(observer)

        def query(i: int) -> float:
            window.search_input.clear()
            term = TOPICS[i % len(TOPICS)]
            window.search_input.setText(term[:-1])
            observer.painted = None
            start = clock()
            QTest.keyClicks(window.search_input, term[-1])
            wait(lambda: observer.painted is not None)
            return (observer.painted - start) * 1000

        def series(name: str, values: list[float]) -> None:
            metrics[name] = {
                "p50_ms": percentile(values, 50),
                "p95_ms": percentile(values, 95),
                "count": len(values),
            }

        metrics["first_query_ms"] = query(0)
        print("First result painted", flush=True)
        append_event(
            paths["events"],
            "first_result_painted",
            first_query_ms=metrics["first_query_ms"],
        )
        wait(lambda: not controller.service.jobs.is_running)
        store = window.search_engine.store
        if store.get_stats()["files_indexed"] != report["files"]:
            raise RuntimeError("Wrong file count at UI startup")
        focus: list[float] = []
        warm: list[float] = []
        preview: list[float] = []
        for i in range(samples):
            if app.platformName() == "windows":
                window.hide()
                idle(10)
                start = clock()
                window._hotkey_listener.callback()
                wait(lambda: window.search_input.hasFocus(), timeout=5)
                focus.append((clock() - start) * 1000)
            warm.append(query(i))
            start = clock()
            window.results_list.preview_selected()
            wait(
                lambda: (
                    window.preview_pane.open_button.isEnabled()
                    and bool(window.preview_pane.text.toPlainText())
                )
            )
            preview.append((clock() - start) * 1000)
            window.close_preview()
        if focus:
            series("hotkey_callback_to_focus", focus)
        print("Warm samples complete", flush=True)
        series("warm", warm)
        series("preview", preview)
        checkpoint()

        started = threading.Event()
        control = JobControl()

        def load() -> None:
            with IndexingEngine(config, store=store) as engine:
                while not control.should_stop:
                    snap = engine.run_job(
                        force=True,
                        control=control,
                        on_committed=lambda _: started.set(),
                    )
                    if snap.outcome == JobOutcome.PAUSED:
                        return
                    if (
                        snap.outcome != JobOutcome.COMPLETE
                        or snap.committed_files != report["files"]
                    ):
                        raise RuntimeError("Concurrent indexing failed")

        with ThreadPoolExecutor(1) as pool:
            job = pool.submit(load)
            try:
                wait(lambda: started.is_set() or job.done())
                if job.done():
                    job.result()
                    raise RuntimeError("Concurrent writer stopped before timing")
                proc.cpu_percent()
                series("during_index", [query(i) for i in range(samples)])
                metrics["resources"]["indexing"] = capture_resource_snapshot(
                    "indexing", cpu_raw=proc.cpu_percent()
                )
            finally:
                start = clock()
                control.request_pause()
                wait(job.done)
                job.result()
                metrics["pause_ack_ms"] = (clock() - start) * 1000

        # Allow residual indexing/watcher work to settle before measuring idle CPU.
        wait(lambda: not controller.service.jobs.is_running, timeout=90)
        settle_ms = max(0, int(round(idle_settle_seconds * 1000)))
        if settle_ms:
            idle(settle_ms)
        metrics["idle_settle_seconds"] = idle_settle_seconds
        proc.cpu_percent()
        idle(IDLE_CPU_SAMPLE_MS)
        idle_cpu_raw = proc.cpu_percent()
        metrics["idle_cpu_percent"] = idle_cpu_raw
        metrics["idle_cpu_normalized_percent"] = idle_cpu_raw / logical_cpus
        metrics["rss_bytes"] = proc.memory_info().rss
        metrics["index_bytes"] = directory_size(home / "db")
        metrics["resources"]["idle"] = capture_resource_snapshot(
            "idle", cpu_raw=idle_cpu_raw
        )
        metrics["watcher_baseline"] = controller.service.watcher_diagnostics()
        checkpoint()

        growth: list[dict[str, Any]] = metrics["growth"]
        prev_drops = int(metrics["watcher_baseline"].get("dropped_events", 0) or 0)
        prev_os_overflows = int(metrics["watcher_baseline"].get("os_overflows", 0) or 0)
        prev_catch_up_runs = int(
            controller.service.indexing_diagnostics().get("catch_up_runs", 0) or 0
        )

        soak_start = clock()
        proc.cpu_percent()
        while clock() - soak_start < target_seconds:
            revision = len(growth)
            path = root / "set-000" / "0.txt"
            edit_started = clock()
            path.write_text(f"orchard harvest revision {revision}", encoding="utf8")
            expected_hash = IndexingEngine._compute_hash(path)

            verified = False
            verify_latency_ms = 0.0
            actual_hash = None
            deadline = edit_started + EDIT_DEADLINE_SECONDS
            while True:
                if controller.service.watcher_running:
                    actual_hash = store.get_file_hash(str(path))
                    if actual_hash == expected_hash:
                        verified = True
                        verify_latency_ms = (clock() - edit_started) * 1000.0
                        break
                now = clock()
                if now >= deadline:
                    verify_latency_ms = (now - edit_started) * 1000.0
                    break
                sleep_ms = int(min(EDIT_POLL_SECONDS, deadline - now) * 1000)
                idle(max(50, sleep_ms))

            elapsed_soak = clock() - soak_start
            completion_percent = (
                min(100.0, (elapsed_soak / target_seconds) * 100.0)
                if target_seconds > 0
                else 100.0
            )
            metrics["elapsed_seconds"] = elapsed_soak
            metrics["completion_percent"] = completion_percent

            watcher_diag = controller.service.watcher_diagnostics()
            indexing_diag = controller.service.indexing_diagnostics()
            if not verified or not controller.service.watcher_running:
                missed_edits += 1
                metrics["missed_scheduled_edits"] = missed_edits
                actual_hash = store.get_file_hash(str(path))
                failure_extra = {
                    "target_path": str(path),
                    "edit_revision": revision,
                    "expected_hash": expected_hash,
                    "actual_hash": actual_hash,
                    "deadline_seconds": EDIT_DEADLINE_SECONDS,
                    "verify_latency_ms": verify_latency_ms,
                    "elapsed_seconds": elapsed_soak,
                    "completion_percent": completion_percent,
                    "watcher": watcher_diag,
                    "indexing": indexing_diag,
                }
                err = RuntimeError(
                    f"Watcher missed soak edit revision {revision} "
                    f"(expected={expected_hash}, actual={actual_hash})"
                )
                record_failure(
                    paths, report, stage="soak", exc=err, extra=failure_extra
                )
                failed = True
                raise err

            # Preserve the 1-sample-per-minute soak cadence when verification is fast.
            remaining_s = (edit_started + EDIT_DEADLINE_SECONDS) - clock()
            if remaining_s > 0 and (clock() - soak_start + remaining_s) < target_seconds:
                idle(int(remaining_s * 1000))
            elif remaining_s > 0:
                rem_target = max(0.0, target_seconds - (clock() - soak_start))
                if rem_target > 0:
                    idle(int(rem_target * 1000))

            elapsed_soak = clock() - soak_start
            completion_percent = (
                min(100.0, (elapsed_soak / target_seconds) * 100.0)
                if target_seconds > 0
                else 100.0
            )
            cpu_raw = proc.cpu_percent()
            cpu_norm = cpu_raw / logical_cpus
            watcher_diag = controller.service.watcher_diagnostics()
            indexing_diag = controller.service.indexing_diagnostics()
            drops = int(watcher_diag.get("dropped_events", 0) or 0)
            os_ovf = int(watcher_diag.get("os_overflows", 0) or 0)
            cu_runs = int(indexing_diag.get("catch_up_runs", 0) or 0)
            in_recovery = bool(
                watcher_diag.get("overflow_active")
                or indexing_diag.get("catch_up_pending")
                or indexing_diag.get("is_running")
                or drops > prev_drops
                or os_ovf > prev_os_overflows
                or cu_runs > prev_catch_up_runs
            )
            prev_drops = drops
            prev_os_overflows = os_ovf
            prev_catch_up_runs = cu_runs
            phase = "watcher_recovery" if in_recovery else "idle"

            sample = {
                "seconds": elapsed_soak,
                "completion_percent": completion_percent,
                "phase": phase,
                "rss": proc.memory_info().rss,
                "disk": directory_size(home / "db"),
                "cpu": cpu_raw,
                "cpu_normalized": cpu_norm,
                "edit_revision": revision,
                "edit_verified_ms": verify_latency_ms,
                "watcher_running": bool(watcher_diag.get("watcher_running")),
                "watcher_queue_depth": int(watcher_diag.get("queue_depth", 0) or 0),
                "watcher_dropped_events": drops,
                "watcher_overflow_bursts": int(
                    watcher_diag.get("overflow_bursts", 0) or 0
                ),
                "watcher_os_overflows": os_ovf,
                "indexing_running": bool(indexing_diag.get("is_running")),
                "indexing_phase": indexing_diag.get("phase"),
                "indexing_outcome": indexing_diag.get("outcome"),
                "catch_up_pending": bool(indexing_diag.get("catch_up_pending")),
                "catch_up_runs": cu_runs,
                "catch_up_requests": int(indexing_diag.get("catch_up_requests", 0) or 0),
            }
            if in_recovery:
                metrics["resources"]["watcher_recovery"] = capture_resource_snapshot(
                    "watcher_recovery", cpu_raw=cpu_raw
                )
            growth.append(sample)
            metrics["elapsed_seconds"] = elapsed_soak
            metrics["completion_percent"] = completion_percent
            metrics["watcher_final"] = watcher_diag
            metrics["indexing_final"] = indexing_diag
            append_event(
                paths["events"],
                "soak_sample",
                revision=revision,
                elapsed_seconds=round(elapsed_soak, 2),
                completion_percent=round(completion_percent, 2),
                phase=phase,
                rss=sample["rss"],
                disk=sample["disk"],
                cpu=cpu_raw,
                cpu_normalized=round(cpu_norm, 3),
                edit_verified_ms=round(verify_latency_ms, 2),
                queue_depth=sample["watcher_queue_depth"],
                dropped=drops,
                os_overflows=os_ovf,
                catch_up_runs=cu_runs,
            )
            checkpoint()

        final_watcher = controller.service.watcher_diagnostics()
        metrics["watcher_final"] = final_watcher
        metrics["indexing_final"] = controller.service.indexing_diagnostics()
        drops_total = int(final_watcher.get("dropped_events", 0) or 0)
        baseline_drops = int(metrics["watcher_baseline"].get("dropped_events", 0) or 0)
        unexpected_drops = max(0, drops_total - baseline_drops)
        metrics["summary"] = compute_resource_summary(
            growth,
            logical_cpus=logical_cpus,
            idle_cpu_normalized_percent=metrics["idle_cpu_normalized_percent"],
            unexpected_watcher_drops=unexpected_drops,
            missed_scheduled_edits=missed_edits,
            unhandled_exceptions=unhandled_exceptions,
            stuck_processes_after_shutdown=0,
        )
        checkpoint()
    except BaseException as exc:
        unhandled_exceptions += 1
        metrics["unhandled_exceptions"] = unhandled_exceptions
        if not failed:
            record_failure(
                paths,
                report,
                stage="desktop",
                exc=exc,
                extra={
                    "watcher": controller.service.watcher_diagnostics(),
                    "indexing": controller.service.indexing_diagnostics(),
                },
            )
            failed = True
        raise
    finally:
        metrics["quit_start"] = clock()
        QTimer.singleShot(0, controller.request_quit)
        app.exec()
        if not failed:
            report["updated_at_utc"] = _utc_now()
            report["desktop_shutdown_complete"] = True
            atomic_write_json(paths["partial"], report)
        _detach_events_log_handler(log_handler)


def _check_orphan_children(parent_pid: int) -> int:
    try:
        import psutil

        return len(psutil.Process(parent_pid).children(recursive=True))
    except Exception:
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--models", type=Path, default=Path.home() / ".haydar/models")
    parser.add_argument("--sizes", type=int, nargs="+", default=[1000, 5000, 10000])
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--samples", type=int, default=100)
    parser.add_argument("--hours", type=float, default=0)
    parser.add_argument(
        "--idle-settle-seconds",
        type=float,
        default=DEFAULT_IDLE_SETTLE_SECONDS,
    )
    parser.add_argument(
        "--worker", choices=("index", "desktop"), help=argparse.SUPPRESS
    )
    parser.add_argument("--run-id", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if (
        min(*args.sizes, args.repeat, args.samples) <= 0
        or args.hours < 0
        or args.idle_settle_seconds < 0
    ):
        parser.error(
            "Use positive sizes, repetitions and samples, and nonnegative hours and idle-settle-seconds"
        )
    output_dir = args.output.resolve()
    if args.worker:
        home = Path(os.environ["HAYDAR_HOME"])
        root = home.parent / "corpus"
        run_id = args.run_id or "worker"
        if args.worker == "index":
            index(home, root, output_dir, run_id)
        else:
            desktop(
                home,
                root,
                output_dir,
                run_id,
                args.samples,
                args.hours,
                args.idle_settle_seconds,
            )
        return 0

    output_dir.mkdir(parents=True, exist_ok=True)
    for count in args.sizes:
        for run in range(args.repeat):
            run_id = f"{count}-{run + 1}"
            paths = artifact_paths(output_dir, run_id)
            with tempfile.TemporaryDirectory(prefix="haydar-desktop-") as tmp:
                home = Path(tmp) / "profile"
                corpus(Path(tmp) / "corpus", count)
                model = "models--sentence-transformers--all-MiniLM-L6-v2"
                shutil.copytree(args.models / model, home / "models" / model)
                try:
                    for stage in ("index", "desktop"):
                        subprocess.run(
                            [
                                sys.executable,
                                __file__,
                                "--worker",
                                stage,
                                "--output",
                                str(output_dir),
                                "--run-id",
                                run_id,
                                "--samples",
                                str(args.samples),
                                "--hours",
                                str(args.hours),
                                "--idle-settle-seconds",
                                str(args.idle_settle_seconds),
                            ],
                            env=dict(
                                os.environ,
                                HAYDAR_HOME=str(home),
                                HF_HUB_OFFLINE="1",
                                CUDA_VISIBLE_DEVICES="",
                                OMP_NUM_THREADS="4",
                                HAYDAR_BENCH_START=str(time.perf_counter()),
                            ),
                            check=True,
                            timeout=3600 + args.hours * 3600,
                        )
                except BaseException as exc:
                    if not paths["failure"].exists():
                        existing = None
                        if paths["partial"].exists():
                            try:
                                existing = _load_report(paths)
                            except Exception:
                                existing = None
                        record_failure(paths, existing, stage="runner", exc=exc)
                    raise

                stuck = _check_orphan_children(os.getpid())
                report = _load_report(paths)
                ui = report["desktop"]
                ui["quit_ms"] = (time.perf_counter() - ui.pop("quit_start")) * 1000
                summary = ui.get("summary")
                if isinstance(summary, dict) and isinstance(
                    summary.get("thresholds"), dict
                ):
                    summary["thresholds"]["stuck_processes_after_shutdown"] = {
                        "value": stuck,
                        "threshold": 0,
                        "triggered": stuck > 0,
                    }
                report["status"] = "completed"
                report["completed_at_utc"] = _utc_now()
                report["updated_at_utc"] = report["completed_at_utc"]
                report["stuck_processes_after_shutdown"] = stuck
                atomic_write_json(paths["partial"], report)
                atomic_write_json(paths["final"], report, indent=2)
                append_event(
                    paths["events"],
                    "run_completed",
                    run_id=run_id,
                    quit_ms=round(ui["quit_ms"], 2),
                    stuck_processes=stuck,
                )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
