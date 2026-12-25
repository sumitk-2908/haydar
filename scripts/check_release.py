"""Validate release identity before a tag can publish artifacts."""

import argparse
import re
from importlib.metadata import version
from pathlib import Path

from packaging.version import Version


def validate(tag: str, package: str, source: str, installer: str, changelog: str) -> bool:
    if not re.fullmatch(r"v\d+\.\d+\.\d+(?:-?(?:a|alpha|b|beta|rc)\.?\d+)?", tag):
        raise ValueError(f"Unsupported release tag {tag!r}")
    expected = Version(tag)
    for name, value in (
        ("installed package", package), ("source", source),
        ("installer", installer), ("changelog", changelog),
    ):
        if Version(value) != expected:
            raise ValueError(f"{name} version {value!r} disagrees with {tag}")
    return expected.is_prerelease


def main():
    from haydar import __version__

    parser = argparse.ArgumentParser()
    parser.add_argument("tag")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    installer = (root / "installer/haydar.iss").read_text(encoding="utf8")
    changelog = (root / "CHANGELOG.md").read_text(encoding="utf8")
    default = re.search(r'^\s*#define AppVersion "([^"]+)"', installer, re.M)
    release = re.search(r"^## \[([0-9][^\]]*)\]", changelog, re.M)
    if not default or not release:
        raise ValueError("Missing installer version or released changelog heading")
    candidate = validate(args.tag, version("haydar"), __version__, default[1], release[1])
    print(f"Verified {args.tag} (prerelease={candidate})")
    if args.output:
        with args.output.open("a", encoding="utf8") as output:
            output.write(f"prerelease={str(candidate).lower()}\n")


if __name__ == "__main__":
    main()
