"""Release checks run offline with synthetic files."""

import hashlib
import importlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SHELL = shutil.which("pwsh") or shutil.which("powershell")


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return importlib.import_module("build_workspace")


def test_cleanup_scope(workspace, tmp_path):
    root = workspace.create_workspace()
    (root / "dist").mkdir()
    (root / "work").mkdir()
    (root / "work" / "obj").touch()
    extra = root / "diagnostics.log"
    extra.touch()
    workspace.cleanup(root, dry_run=True)
    assert (root / "work" / "obj").exists()
    marker = root / workspace.MANIFEST
    good = marker.read_text()
    marker.write_text(json.dumps({"workspace": str(root), "artifacts": [".."]}))
    with pytest.raises(ValueError):
        workspace.cleanup(root)
    marker.write_text(good)
    with pytest.raises(ValueError):
        workspace.cleanup(tmp_path)
    workspace.cleanup(root)
    assert (
        extra.exists() and not (root / "work").exists() and not (root / "dist").exists()
    )


@pytest.mark.parametrize("failed", [False, True])
def test_temporary_build_retains_failure_log(workspace, tmp_path, monkeypatch, failed):
    def run(command, **kwargs):
        if "--workpath" in command:
            Path(command[command.index("--workpath") + 1]).mkdir()
            if failed:
                raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(subprocess, "run", run)
    if failed:
        with pytest.raises(subprocess.CalledProcessError):
            workspace.build(keep=False)
        (root,) = tmp_path.iterdir()
        assert (root / "build.log").exists() and not (root / "work").exists()
    else:
        workspace.build(keep=False)
        assert not list(tmp_path.iterdir())


def test_unsigned_release_integrity(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    release = importlib.import_module("release_checksums")
    for name in (*release.PACKAGES, *release.EXTRAS):
        (tmp_path / name).write_bytes(name.encode())
    release.checksums(tmp_path, tmp_path, verify=False)
    release.checksums(tmp_path, tmp_path, verify=True)
    lines = (tmp_path / "SHA256SUMS.txt").read_text().splitlines()
    assert [line.split()[1] for line in lines] == [*release.PACKAGES, *release.EXTRAS]
    for name in (
        "install.ps1",
        *release.PACKAGES,
        "SHA256SUMS.txt",
        release.PACKAGES[0] + ".sha256",
    ):
        target = tmp_path / name
        original = target.read_bytes()
        target.write_bytes(b"changed")
        with pytest.raises(ValueError, match="verification failed"):
            release.checksums(tmp_path, tmp_path, verify=True)
        target.write_bytes(original)
    (tmp_path / "verify.ps1").unlink()
    with pytest.raises(ValueError, match="Missing"):
        release.checksums(tmp_path, tmp_path, verify=False)


@pytest.mark.skipif(not SHELL, reason="PowerShell required")
def test_offline_verifier(tmp_path):
    asset = tmp_path / "haydar-win-x64.zip"
    asset.write_bytes(b"fixture")
    digest = hashlib.sha256(asset.read_bytes()).hexdigest()
    sidecar = tmp_path / (asset.name + ".sha256")
    args = [
        SHELL,
        "-NoProfile",
        "-NonInteractive",
        "-File",
        "verify.ps1",
        "-Path",
        str(asset),
    ]
    for value in (
        None,
        "bad",
        "0" * 64,
        digest + "  other.exe",
        digest + "\nextra",
        digest + "  " + asset.name,
    ):
        if value:
            sidecar.write_text(value)
        expected = value == digest + "  " + asset.name
        result = subprocess.run(args, cwd=ROOT, capture_output=True, timeout=30)
        assert (result.returncode == 0) == expected, result.stderr


@pytest.mark.skipif(not SHELL, reason="PowerShell required")
def test_installer_refuses_bad_downloads(tmp_path):
    asset = tmp_path / "Haydar-Setup-x64.exe"
    asset.write_bytes(b"synthetic payload")
    checksum = hashlib.sha256(asset.read_bytes()).hexdigest()
    marker = tmp_path / "launch-requested"
    args = [
        SHELL,
        "-NoProfile",
        "-NonInteractive",
        "-File",
        "tests/installer_checksum_checks.ps1",
        str(tmp_path),
    ]
    for line in (None, "broken", "0" * 64, checksum + "  other.exe", checksum):
        if line:
            (tmp_path / (asset.name + ".sha256")).write_text(line)
        run = subprocess.run(args, cwd=ROOT, capture_output=True, timeout=30)
        assert marker.exists() == (line == checksum), run.stderr
        assert (run.returncode == 0) == (line == checksum), run.stderr


def test_publication_requires_lifecycle():
    workflow = (ROOT / ".github/workflows/build.yml").read_text(encoding="utf-8")
    assert "publish:\n    needs: [lifecycle, build]" in workflow
    assert "needs: [test, docs]" in workflow
    assert "mkdocs build --strict" in workflow
    assert "prerelease: ${{ fromJSON(needs.build.outputs.prerelease) }}" in workflow
    assert "installer_lifecycle_probe.ps1" in workflow
    assert workflow.index("release_checksums.py --verify") < workflow.index(
        "Create Release"
    )
    assert "dist/SHA256SUMS.txt" in workflow


def test_version_gate(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from check_release import validate

    assert validate("v1.0.0-rc.1", "1.0.0rc1", "1.0.0rc1", "1.0.0rc1", "1.0.0-rc.1")
    assert not validate("v1.0.0", *(["1.0.0"] * 4))
    for i in range(4):
        values = ["1.0.0"] * 4
        values[i] = "0.9.0"
        with pytest.raises(ValueError):
            validate("v1.0.0", *values)
    with pytest.raises(ValueError):
        validate("vlatest", *(["1.0.0"] * 4))


@pytest.mark.skipif(not SHELL, reason="PowerShell required")
@pytest.mark.parametrize("failure", ["download", "installer"])
def test_interrupted_install(tmp_path, failure):
    asset = tmp_path / "Haydar-Setup-x64.exe"
    asset.write_bytes(b"test installer")
    (tmp_path / (asset.name + ".sha256")).write_text(hashlib.sha256(asset.read_bytes()).hexdigest())
    existing = tmp_path / "Haydar" / "haydar.exe"
    existing.parent.mkdir()
    existing.write_bytes(b"previous")
    result = subprocess.run(
        [SHELL, "-NoProfile", "-NonInteractive", "-File",
         "tests/installer_checksum_checks.ps1", str(tmp_path), failure],
        capture_output=True, timeout=30, cwd=ROOT,
    )
    assert result.returncode != 0
    assert b"simulated interruption" in result.stdout + result.stderr
    assert (tmp_path / "launch-requested").exists() == (failure == "installer")
    assert not list(tmp_path.glob("haydar_install_*"))
    assert existing.read_bytes() == b"previous"
