"""Create or independently recheck every checksum in an unsigned release."""

import argparse
import hashlib
from pathlib import Path

PACKAGES = ("Haydar-Setup-x64.exe", "haydar-win-x64.zip")
EXTRAS = ("install.ps1", "uninstall.ps1", "verify.ps1", "THIRD_PARTY_NOTICES.md")


def checksums(dist: Path, source: Path, *, verify: bool) -> None:
    lines = []
    for name in (*PACKAGES, *EXTRAS):
        path = (dist if name in PACKAGES else source) / name
        if not path.is_file() or not path.stat().st_size:
            raise ValueError(f"Missing or empty release file: {path}")
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        lines.append(f"{digest}  {name}\n")

    outputs = {
        f"{name}.sha256": line for name, line in zip(PACKAGES, lines, strict=False)
    }
    outputs["SHA256SUMS.txt"] = "".join(lines)
    for name, content in outputs.items():
        target = dist / name
        if verify:
            if target.read_bytes() != content.encode("ascii"):
                raise ValueError(f"Checksum verification failed: {target}")
        else:
            target.write_bytes(content.encode("ascii"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=Path("dist"))
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    checksums(args.dist, Path(__file__).resolve().parents[1], verify=args.verify)
