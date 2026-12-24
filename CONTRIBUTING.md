# Contributing to Haydar

## Set up a Windows checkout

Use 64-bit Windows and Python 3.11 or newer. CI targets Python 3.11, 3.12 and 3.13. Run these commands in PowerShell.

```powershell
git clone https://github.com/sumitk-2908/haydar.git
cd haydar
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev,ocr]"
python scripts/pull-rg.py
python -m haydar --version
```

- `pyproject.toml` declares runtime dependencies and optional extras. The Windows CI jobs install the versions in `requirements-lock.txt` first. That file pins a subset of packages.
- The `ocr` extra installs Pillow and pytesseract. The native engine is separate. See [image text search](docs/quick-start.md#image-text-search).
- `pull-rg.py` prepares `src/haydar/bin/rg.exe` for source runs and PyInstaller. It reuses an existing binary and verifies the pinned archive when extracting a new one.
- The npm manifest and lockfile are for optional Playwright tooling. Use `npm ci` to restore it. The Python app and its test suite run independently of Node.js.

## Run the app

```powershell
python -m haydar.gui_main
```

The GUI opens first-run setup for an unconfigured profile. Select a small folder for development. The installed `haydar-ui` entry point starts the same GUI. Run `python -m haydar --help` for the CLI, or `python -m haydar search "notes" --mode keyword` after setup.

By default the source and packaged apps share `%USERPROFILE%\.haydar`. For isolated development, set the following variable **before** launching either command in this shell.

```powershell
$env:HAYDAR_HOME = Join-Path $env:TEMP ("haydar-dev-" + [guid]::NewGuid())
```

This redirects Haydar's data, including model downloads. It does not change the Windows Documents folder, watched folders or the operating system's Startup directory. Review the selected folders. Remove the override with `Remove-Item Env:HAYDAR_HOME` when finished.

## Find the right code

| Area | Start here |
| --- | --- |
| GUI launch, tray and single-instance handling | [gui_main.py](src/haydar/gui_main.py), [ui/application.py](src/haydar/ui/application.py) |
| Search, preview and settings widgets | [ui/](src/haydar/ui/) |
| First run, job orchestration and recovery | [setup.py](src/haydar/setup.py), [application.py](src/haydar/application.py), [lifecycle.py](src/haydar/lifecycle.py) |
| Discovery, extraction, caching and file events | [indexer/](src/haydar/indexer/) |
| Ranking, ripgrep streaming and vector storage | [search/](src/haydar/search/) |
| Command line and configuration | [cli.py](src/haydar/cli.py), [config.py](src/haydar/config.py) |
| Regression tests and fixtures | [tests/](tests/), [conftest.py](tests/conftest.py) |
| Benchmarks, packaging probes and binary provisioning | [scripts/](scripts/) |
| Windows distribution | [haydar.spec](haydar.spec), [installer/](installer/), [release workflow](.github/workflows/build.yml) |
| User documentation | [docs/](docs/), [mkdocs.yml](mkdocs.yml) |

### Design constraints

- Keep indexer imports out of `ui/`. Expose index information and text previews through `search/`. The controller delegates lifecycle operations to `ApplicationService`. See [Architecture](docs/architecture.md).
- Preserve lazy model loading in `HybridSearch` and `IndexingEngine`. Report vector store failures with `VectorStoreError` so callers can decide how to present them.
- Keep checksum verification in the ripgrep download path. Update pins with the version.
- Review `CURRENT_SCHEMA_VERSION` for incompatible index changes. JSON format changes use `CONFIG_FORMAT_VERSION` and migration tests.
- Use `tmp_haydar` for tests that touch profile data. Several modules bind path constants at import time. Patch any new copies in the fixture.

## Run the checks

```powershell
python -m pip check
ruff check src tests scripts
mypy src/haydar
python -m pytest tests -m "not slow" --cov=haydar --cov-fail-under=65
python -m pytest -m slow tests/test_scale.py
```

The [CI workflow](.github/workflows/ci.yml) applies the 65% coverage threshold to the non-slow suite and runs the scale tests on a schedule. Plain `python -m pytest` includes both groups. The scale suite uses 5,000 generated files and a mocked vector store. See [Performance](docs/performance.md) for measurements with real embeddings.

For a focused run, use `python -m pytest tests/test_hybrid_search.py tests/test_rg_parser.py`. To run Qt tests without showing windows, set `$env:QT_QPA_PLATFORM = "offscreen"` in a test shell. The accessibility suite launches `tests/qt_window_checks.py` in separate processes with the offscreen and native Windows Qt plugins. A crash fails the check and records the failing process output. The native check briefly displays a window. To check with Narrator, tab from Search through Keyword, Semantic and Settings, reverse with Shift+Tab, and confirm that Space and Ctrl+Tab announce the checked mode. Check that Enter opens the selected file and Ctrl+Enter reveals it once.

## Build docs and packages

```powershell
python -m pip install -e ".[docs]" build pyinstaller
python -m mkdocs build --strict
python -m build
pyinstaller haydar.spec
.\dist\haydar\haydar-cli.exe --version
.\dist\haydar\haydar-cli.exe ocr-status
python scripts/packaged_startup_probe.py --exe dist/haydar/haydar.exe
```

MkDocs writes to `site/`. The Python build produces a source archive and wheel in `dist/`. PyInstaller produces both executables and their shared runtime under `dist/haydar/`. The probe starts the frozen GUI in a disposable profile and checks startup through the beginning of setup. The release workflow additionally uses Inno Setup 6, creates a ZIP and generates checksums.

### Disposable builds and release checks

Run `python scripts/build_workspace.py` for a temporary PyInstaller build and startup check. It prints a unique workspace under the system temporary directory. The helper removes generated work and distribution folders on exit and retains a failure log. Use `--keep-artifacts` to inspect both folders. Preview cleanup with `python scripts/build_workspace.py --cleanup "<workspace>" --dry-run` and omit `--dry-run` to remove the recorded build directories. It refuses unrelated paths and linked entries.

After building the installer and ZIP in `dist/`, run `python scripts/release_checksums.py` followed by `python scripts/release_checksums.py --verify`. The release workflow verifies the unsigned artifacts on a fresh GitHub-hosted Windows runner. It checks the extracted ZIP, per-user install, Start Menu shortcut, uninstall entry, upgrade and removal. The upgrade check uses an Inno Setup fixture with the same application ID, version 0.0.0 and placeholder executables. Sample configuration and index files must survive. Failed lifecycle checks upload installer logs. Manual workflow runs validate without publishing. Only a successful version tag run publishes the checked packages.

## Submit changes

Include focused tests, update the relevant guide and add a user-facing entry under [Unreleased](CHANGELOG.md) when appropriate. Report the checks you ran and any skipped validation. For bugs, include your Windows and Python versions, reproduction steps and redacted log excerpts. Report vulnerabilities through [the security policy](SECURITY.md).
