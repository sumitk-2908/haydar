"""Exercise a Windows package with a local model, synthetic files and a private profile."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path


def documents(root: Path) -> dict[str, str]:
    from docx import Document
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    texts = {
        "garden.txt": "The orchard harvest includes pears and red apples.",
        "stars.pdf": "An astronomical telescope observes distant spiral galaxies.",
        "travel.docx": "A railway ticket reserves a seat on the midnight train.",
    }
    (root / "garden.txt").write_text(texts["garden.txt"], encoding="utf8")
    doc = Document()
    doc.add_paragraph(texts["travel.docx"])
    doc.save(str(root / "travel.docx"))
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})
    })
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 50 740 Td ({texts['stars.pdf']}) Tj ET".encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    writer.write(root / "stars.pdf")
    return texts


def check(package: Path, snapshot: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="haydar-package-") as directory:
        root = Path(directory)
        home = root / "profile"
        docs = root / "documents"
        docs.mkdir()
        texts = documents(docs)
        hashes = {p: hashlib.sha256(p.read_bytes()).digest() for p in docs.iterdir()}
        target = home / "models/models--sentence-transformers--all-MiniLM-L6-v2/snapshots"
        shutil.copytree(snapshot, target / snapshot.name)
        config = home / "config.json"
        config.write_text(json.dumps({
            "folders": [], "excluded_patterns": [], "update_check_interval_hours": 0,
        }), encoding="utf8")
        env = dict(os.environ, HAYDAR_HOME=str(home), HF_HUB_OFFLINE="1",
                   COLUMNS="240", NO_COLOR="1", OMP_NUM_THREADS="4")

        def cli(*args):
            result = subprocess.run(
                [package / "haydar-cli.exe", *args], cwd=root, env=env, capture_output=True,
                timeout=240, encoding="utf8", errors="replace",
            )
            if result.returncode:
                raise RuntimeError(result.stdout + result.stderr)
            return result.stdout

        cli("init", "--yes", "--folders", str(docs))
        for mode in ("semantic", "keyword"):
            for title in ("GARDEN", "arde", "garden.txt"):
                answer = cli("search", title, "--mode", mode, "--limit", "1")
                if "garden.txt" not in answer:
                    raise RuntimeError(answer)
            print(f"Verified exact and partial filename matches in {mode}", flush=True)
        for filename, query in texts.items():
            answer = cli("search", query, "--mode", "semantic", "--limit", "1")
            if filename not in answer:
                raise RuntimeError(answer)
            print(f"Verified top result for {filename}", flush=True)
        # A complete stopped profile is safe to copy. Do not swap generations
        # manually or let a rollback restore the previous folder restrictions.
        backup = root / "snapshot"
        shutil.copytree(home, backup)
        cli("reindex", "--yes")
        settings = json.loads(config.read_text(encoding="utf8"))
        settings["excluded_patterns"] = ["garden.txt"]
        config.write_text(json.dumps(settings), encoding="utf8")
        cli("index-rollback")
        for mode in ("semantic", "keyword"):
            answer = cli("search", "orchard", "--mode", mode)
            if "garden.txt" in answer:
                raise RuntimeError(f"Excluded file returned after rollback in {mode}")
        # Rehearse restoring the matching application snapshot in another
        # directory, retaining the latest restrictions before the first query.
        env["HAYDAR_HOME"] = str(backup)
        restored = backup / "config.json"
        prior = json.loads(restored.read_text(encoding="utf8"))
        for key in ("folders", "excluded_patterns"):
            prior[key] = settings[key]
        restored.write_text(json.dumps(prior), encoding="utf8")
        answer = cli("search", texts["travel.docx"], "--limit", "1")
        if "travel.docx" not in answer or "garden.txt" in cli("search", "orchard"):
            raise RuntimeError("Restored scope or expected result failed")
        if hashes != {p: hashlib.sha256(p.read_bytes()).digest() for p in docs.iterdir()}:
            raise RuntimeError("The source corpus changed")
        print("Rollback and matching-profile restore passed. Documents unchanged.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path)
    parser.add_argument("snapshot", type=Path)
    args = parser.parse_args()
    check(args.package.resolve(), args.snapshot.resolve())
