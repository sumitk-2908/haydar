"""Exercise an instrumented Haydar package against a disposable synthetic corpus."""

import argparse
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path


def check(package: Path | None, snapshot: Path, log: Path):
    with tempfile.TemporaryDirectory(prefix="haydar-offline-") as directory:
        root = Path(directory)
        home = root / "profile"
        docs = root / "documents"
        docs.mkdir()
        (docs / "sample.txt").write_text("The quartz crystal is transparent.")
        target = home / "models/models--sentence-transformers--all-MiniLM-L6-v2/snapshots" / snapshot.name
        shutil.copytree(snapshot, target)
        (home / "config.json").write_text(json.dumps({"folders": [], "excluded_patterns": [], "update_check_interval_hours": 0}))
        report = root / "gui.txt"
        env = dict(os.environ, HAYDAR_HOME=str(home), HAYDAR_ATTEMPT_LOG=str(log),
                   HAYDAR_GUI_REPORT=str(report), QT_QPA_PLATFORM="offscreen", HF_HUB_OFFLINE="1")
        log.parent.mkdir(parents=True, exist_ok=True)
        log.touch(exist_ok=False)

        def launch(executable, *args):
            before = len(log.read_text().splitlines())
            if package is None:
                import sys

                driver = "scripts/offline_gui.py" if executable == "haydar.exe" else "src/haydar/__main__.py"
                env["PYTHONPATH"] = str(Path("src").resolve())
                command = [sys.executable, "-c", "import runpy; runpy.run_path('scripts/offline_hook.py'); "
                           f"runpy.run_path('{driver}',run_name='__main__')"]
            else:
                command = [package / executable]
            process = subprocess.run([*command, *args], env=env, capture_output=True,
                                     timeout=120, encoding="utf8", errors="replace")
            if process.returncode:
                raise RuntimeError(process.stdout + process.stderr)
            records = log.read_text().splitlines()
            if len(records) <= before or any(not line.endswith(" armed") for line in records):
                raise RuntimeError("Missing hook or unexpected socket activity. Inspect the attempt log.")
            return process.stdout

        launch("haydar-cli.exe", "init", "--yes", "--folders", str(docs))
        for cycle in range(2):
            if cycle:
                # The second start must stay local even without the Hub test override.
                env.pop("HF_HUB_OFFLINE", None)
            for mode in ("semantic", "keyword"):
                output = launch("haydar-cli.exe", "search", "quartz", "--mode", mode)
                if "sample.txt" not in output:
                    raise RuntimeError(output)
            env["HAYDAR_TEST_CLEAR"] = str(cycle)
            launch("haydar.exe")
            if not report.is_file():
                raise RuntimeError("Desktop did not complete both searches and preview")
            report.unlink()
        if any(p.is_file() for p in (home / "db").rglob("*")) or any((home / "cache").glob("*.txt")):
            raise RuntimeError("Index was not cleared")
        if not (docs / "sample.txt").is_file() or not (home / "config.json").is_file():
            raise RuntimeError("Unexpected data loss")
        print("Both modes and preview passed across restarts. Zero Python socket attempts.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("package", "snapshot", "log"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    check(None if str(args.package) == "source" else args.package.resolve(), args.snapshot.resolve(), args.log.resolve())
