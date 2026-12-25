"""Fresh-process CPU benchmark for a disposable Windows desktop profile."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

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


def corpus(root, count):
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


def index(home, root, output):
    from bench_index import corpus_stats, machine_metadata, run_once

    from haydar.config import HaydarConfig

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
    output.write_text(
        json.dumps(
            dict(
                machine=machine_metadata(),
                files=count,
                corpus_bytes=size,
                mix={
                    ext: len(list(root.rglob("*." + ext)))
                    for ext in ("txt", "md", "csv", "py", "json")
                },
                index=vars(result),
            )
        ),
        encoding="utf8",
    )


def desktop(home, root, output, samples, hours):
    import psutil
    from bench_index import directory_size, percentile
    from PySide6.QtCore import QEvent, QEventLoop, QObject, QTimer
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from haydar.config import HaydarConfig
    from haydar.indexer.engine import IndexingEngine, JobControl, JobOutcome
    from haydar.ui.application import GuiApplicationController
    from haydar.ui.results import ResultItem

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    config = HaydarConfig.load()
    controller = GuiApplicationController(app, config)
    report = json.loads(output.read_text())
    metrics = report["desktop"] = {"platform": app.platformName(), "samples": samples}
    proc = psutil.Process()
    clock = time.perf_counter

    def idle(ms):
        loop = QEventLoop()
        QTimer.singleShot(ms, loop.quit)
        loop.exec()

    def wait(predicate, timeout=90):
        end = clock() + timeout
        while not predicate():
            if clock() > end:
                raise TimeoutError(
                    f"Desktop benchmark stalled at {window.status_label.text()}"
                )
            idle(5)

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

    controller.start()
    window = controller.search_window
    wait(lambda: window.search_input.hasFocus())
    metrics["cold_focus_ms"] = (
        clock() - float(os.environ["HAYDAR_BENCH_START"])
    ) * 1000
    observer = Paint()
    app.installEventFilter(observer)

    def query(i):
        window.search_input.clear()
        term = TOPICS[i % len(TOPICS)]
        window.search_input.setText(term[:-1])
        observer.painted = None
        start = clock()
        QTest.keyClicks(window.search_input, term[-1])
        wait(lambda: observer.painted is not None)
        return (observer.painted - start) * 1000

    def series(name, values):
        metrics[name] = {
            "p50_ms": percentile(values, 50),
            "p95_ms": percentile(values, 95),
            "count": len(values),
        }

    try:
        metrics["first_query_ms"] = query(0)
        print("First result painted", flush=True)
        wait(lambda: not controller.service.jobs.is_running)
        store = window.search_engine.store
        if store.get_stats()["files_indexed"] != report["files"]:
            raise RuntimeError("Wrong file count at UI startup")
        focus = []
        warm = []
        preview = []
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
        started = threading.Event()
        control = JobControl()

        def load():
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
                series("during_index", [query(i) for i in range(samples)])
            finally:
                start = clock()
                control.request_pause()
                wait(job.done)
                job.result()
                metrics["pause_ack_ms"] = (clock() - start) * 1000
        proc.cpu_percent()
        idle(3000)
        metrics["idle_cpu_percent"] = proc.cpu_percent()
        metrics["rss_bytes"] = proc.memory_info().rss
        metrics["index_bytes"] = directory_size(home / "db")
        growth = metrics["growth"] = []
        start = clock()
        while clock() - start < hours * 3600:
            path = root / "set-000" / "0.txt"
            path.write_text(f"orchard harvest revision {len(growth)}", encoding="utf8")
            idle(60000)
            if not controller.service.watcher_running or store.get_file_hash(
                str(path)
            ) != IndexingEngine._compute_hash(path):
                raise RuntimeError("Watcher missed a soak edit")
            growth.append(
                dict(
                    seconds=clock() - start,
                    rss=proc.memory_info().rss,
                    disk=directory_size(home / "db"),
                    cpu=proc.cpu_percent(),
                )
            )
            output.write_text(json.dumps(report), encoding="utf8")
    finally:
        metrics["quit_start"] = clock()
        QTimer.singleShot(0, controller.request_quit)
        app.exec()
    output.write_text(json.dumps(report), encoding="utf8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--models", type=Path, default=Path.home() / ".haydar/models")
    parser.add_argument("--sizes", type=int, nargs="+", default=[1000, 5000, 10000])
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--samples", type=int, default=100)
    parser.add_argument("--hours", type=float, default=0)
    parser.add_argument(
        "--worker", choices=("index", "desktop"), help=argparse.SUPPRESS
    )
    args = parser.parse_args()
    if min(*args.sizes, args.repeat, args.samples) <= 0 or args.hours < 0:
        parser.error(
            "Use positive sizes, repetitions and samples, and nonnegative hours"
        )
    if args.worker:
        home = Path(os.environ["HAYDAR_HOME"])
        root = home.parent / "corpus"
        if args.worker == "index":
            index(home, root, args.output)
        else:
            desktop(home, root, args.output, args.samples, args.hours)
        return
    args.output.mkdir(parents=True, exist_ok=True)
    for count in args.sizes:
        for run in range(args.repeat):
            with tempfile.TemporaryDirectory(prefix="haydar-desktop-") as tmp:
                home = Path(tmp) / "profile"
                corpus(Path(tmp) / "corpus", count)
                model = "models--sentence-transformers--all-MiniLM-L6-v2"
                shutil.copytree(args.models / model, home / "models" / model)
                result = home / "metrics.json"
                for stage in ("index", "desktop"):
                    subprocess.run(
                        [
                            sys.executable,
                            __file__,
                            "--worker",
                            stage,
                            "--output",
                            str(result),
                            "--samples",
                            str(args.samples),
                            "--hours",
                            str(args.hours),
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
                report = json.loads(result.read_text())
                ui = report["desktop"]
                ui["quit_ms"] = (time.perf_counter() - ui.pop("quit_start")) * 1000
                target = args.output / f"{count}-{run + 1}.json"
                target.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    main()
