"""Build and probe a disposable PyInstaller distribution, keeping failure logs."""

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ARTIFACTS = ("work", "dist")
MANIFEST = "haydar-build.json"


def manifest(root: Path) -> dict:
    return {"workspace": str(root), "artifacts": list(ARTIFACTS)}


def create_workspace() -> Path:
    root = Path(tempfile.gettempdir()).resolve() / f"haydar-build-{uuid.uuid4().hex}"
    root.mkdir(mode=0o700)
    (root / MANIFEST).write_text(json.dumps(manifest(root)), encoding="utf-8")
    return root


def reject_link(path: Path) -> None:
    info = path.lstat()
    if (
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError(f"Refusing linked build path: {path}")


def cleanup(root: Path, *, dry_run: bool = False) -> None:
    base = Path(tempfile.gettempdir()).resolve()
    root = root.absolute()
    if root.parent != base or not re.fullmatch(r"haydar-build-[0-9a-f]{32}", root.name):
        raise ValueError(f"Outside managed build directories: {root}")
    reject_link(root)
    marker = root / MANIFEST
    reject_link(marker)
    if json.loads(marker.read_text(encoding="utf-8")) != manifest(root):
        raise ValueError(f"Invalid workspace manifest: {marker}")

    targets = []
    for name in ARTIFACTS:
        path = root / name
        if not os.path.lexists(path):
            continue
        reject_link(path)
        if not path.is_dir() or path.resolve().parent != root:
            raise ValueError(f"Invalid build directory: {path}")
        for directory, dirs, files in os.walk(path, onerror=raise_walk_error):
            for entry in dirs + files:
                reject_link(Path(directory) / entry)
        targets.append(path)
    for target in targets:
        print("Would remove" if dry_run else "Removing", target)
        if not dry_run:
            shutil.rmtree(target)
    if not dry_run and set(root.iterdir()) == {marker}:
        marker.unlink()
        root.rmdir()


def raise_walk_error(error: OSError) -> None:
    raise error


def build(*, keep: bool) -> None:
    root = create_workspace()
    print(f"Build workspace: {root}", flush=True)
    log = root / "build.log"
    commands = [
        [
            sys.executable,
            "-m",
            "PyInstaller",
            "--workpath",
            str(root / "work"),
            "--distpath",
            str(root / "dist"),
            "haydar.spec",
        ],
        [
            sys.executable,
            "scripts/packaged_startup_probe.py",
            "--exe",
            str(root / "dist/haydar/haydar.exe"),
        ],
    ]
    try:
        with log.open("wb") as stream:
            for command in commands:
                subprocess.run(
                    command,
                    cwd=REPO,
                    check=True,
                    stdout=stream,
                    stderr=subprocess.STDOUT,
                )
        if not keep:
            log.unlink()
    finally:
        if not keep:
            cleanup(root)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--cleanup", type=Path, metavar="WORKSPACE")
    actions.add_argument("--keep-artifacts", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.cleanup:
        cleanup(args.cleanup, dry_run=args.dry_run)
    elif args.dry_run:
        parser.error("--dry-run requires --cleanup")
    else:
        build(keep=args.keep_artifacts)
