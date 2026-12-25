"""Offline MiniLM retrieval audit. Run once per checkout in a fresh interpreter."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

FIXTURE = Path(__file__).with_name("relevance.psv")
NEGATIVES = [
    "glacier retreat in Patagonia",
    "recipes for tofu dumplings",
    "quantum entanglement",
    "orchid propagation",
    "Mars rover wheel failure",
    "jazz saxophone solo",
]
KEYWORDS = {
    "SPOOL_PAUSE_82": "Software/run.log",
    "def retry_mail": "Software/queue.py",
    "compound interest": "Finance/loan.txt",
    "ZEBRA_OMIT_91": "",
    "ABSENT_8734": "",
}


def generate(root):
    from PIL import Image, ImageDraw, ImageFont

    key = []
    for line in FIXTURE.read_text(encoding="utf-8-sig").splitlines():
        name, body, *questions = line.split("|")
        if name.endswith("blank.md"):
            body = "   "
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        group = {"Images": "ocr", "Multilingual": "multilingual"}.get(
            path.parent.name, "english"
        )
        for q in questions:
            key.append((group, q, name, body))
        if group == "ocr":
            image = Image.new("RGB", (1100, 120), "white")
            ImageDraw.Draw(image).text(
                (30, 24), body, "black", font=ImageFont.truetype("arial.ttf", 48)
            )
            image.save(path)
        else:
            if name.endswith("late.md"):
                body = (
                    "Routine maintenance of the station continued today. " * 48
                    + body
                    + " Daily checks were recorded." * 300
                )
            path.write_text(body, encoding="utf8")
    return key


def synthesized_key(key):
    return json.dumps([key, NEGATIVES, KEYWORDS], ensure_ascii=True).encode()


def measure(args, home):
    from haydar.config import HaydarConfig
    from haydar.indexer.engine import IndexingEngine
    from haydar.search.hybrid import HybridSearch

    root = home.parent / "corpus"
    key = generate(root)
    config = HaydarConfig(folders=[str(root)], initialized=True)
    config.excluded_patterns = ["omit.txt"]
    if args.tokens:
        config.chunk_size = args.tokens
        config.chunk_overlap = round(args.tokens * 0.15)
    config.ensure_dirs()
    report = {
        "fixture": hashlib.sha256(synthesized_key(key)).hexdigest(),
        "size": config.chunk_size,
        "overlap": config.chunk_overlap,
    }
    with IndexingEngine(config) as engine:
        snapshot = engine.run_job(force=True)
        if (
            snapshot.outcome.value != "complete"
            or snapshot.errors
            or not snapshot.committed_files
        ):
            raise RuntimeError(snapshot.to_stats())
        store = engine.store
        report["chunks"] = snapshot.committed_chunks
        report["revision"] = (
            next((home / "models").glob("*/refs/main")).read_text().strip()
        )
        found = {
            Path(p).relative_to(root).as_posix() for p in store.get_all_file_paths()
        }
        expected = {
            p.relative_to(root).as_posix()
            for p in root.rglob("*")
            if p.is_file()
            and p.name not in {"empty.txt", "blank.md", "omit.txt"}
            and not (snapshot.ocr_deferred and p.suffix == ".png")
        }
        report["scope_errors"] = sorted(expected ^ found)
        report["uncovered"] = sorted(
            {
                name
                for _, _, name, body in key
                if name in found
                and not any(
                    body in doc
                    for doc in store.collection.get(
                        where={"file_path": str(root / name)}, include=["documents"]
                    )["documents"]
                )
            }
        )
        search = HybridSearch(config)
        search._store = store
        for group in ("english", "multilingual", "ocr"):
            ranks, missed, wrong = {}, [], []
            for i, (kind, query, name, body) in enumerate(key):
                if kind != group:
                    continue
                rows = search.search(query, limit=5)
                paths = [Path(r.file_path).relative_to(root).as_posix() for r in rows]
                rank = paths.index(name) + 1 if name in paths else 0
                ranks[str(i)] = rank
                if paths and Path(paths[0]).parent != Path(name).parent:
                    wrong.append(i)
                if not rank or body not in (
                    getattr(rows[rank - 1], "passage", "") + rows[rank - 1].snippet
                ):
                    missed.append(i)
            n = len(ranks)
            report[group] = dict(
                hit1=sum(r == 1 for r in ranks.values()) / n,
                hit5=sum(bool(r) for r in ranks.values()) / n,
                mrr5=sum(1 / r for r in ranks.values() if r) / n,
                ranks=ranks,
                missed_passages=missed,
                wrong_top_folder=wrong,
            )
        report["ocr_deferred"] = snapshot.ocr_deferred
        report["negative_top_scores"] = [
            next((r.score for r in search.search(q, limit=5)), None) for q in NEGATIVES
        ]
        report["keyword_failures"] = []
        for i, (q, name) in enumerate(KEYWORDS.items()):
            hits = search.search(q, limit=5, mode="keyword")
            if [Path(r.file_path).relative_to(root).as_posix() for r in hits] != (
                [name] if name else []
            ):
                report["keyword_failures"].append(i)
    if args.compare:
        old = json.loads(args.compare.read_text())
        if (old["fixture"], old["revision"]) != (report["fixture"], report["revision"]):
            raise ValueError("Fixture or model changed")
        for group in ("english", "multilingual", "ocr"):
            report[group]["regressions"] = [
                i
                for i, r in old[group]["ranks"].items()
                if r and (report[group]["ranks"][i] or 6) > r
            ]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--tokens", type=int, choices=(160, 224))
    parser.add_argument("--compare", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--models", type=Path, default=Path.home() / ".haydar/models")
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child:
        measure(args, Path(os.environ["HAYDAR_HOME"]))
        return
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
        home = Path(temp) / "profile"
        name = "models--sentence-transformers--all-MiniLM-L6-v2"
        shutil.copytree(args.models / name, home / "models" / name)
        (home / "bin").mkdir()
        shutil.copy(
            Path(__file__).resolve().parents[1] / "src/haydar/bin/rg.exe", home / "bin"
        )
        subprocess.run(
            [sys.executable, *sys.argv, "--child"],
            check=True,
            env=dict(
                os.environ,
                HAYDAR_HOME=str(home),
                HF_HUB_OFFLINE="1",
                CUDA_VISIBLE_DEVICES="",
                OMP_NUM_THREADS="4",
            ),
        )


if __name__ == "__main__":
    main()
