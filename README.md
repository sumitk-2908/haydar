# Haydar

**Local file search for Windows 10 and 11 · Python 3.11+ · [MIT](LICENSE)**

Haydar helps you find a file when you remember what it said but forgot its name. Press **Ctrl+Space** to search indexed documents by meaning, or switch to **Keyword** to find a phrase or code pattern directly on disk.

![Haydar showing semantic search results for “working without internet” in a sample project](docs/assets/search.png)

*The first result mentions losing internet access on trains. Haydar ranked these eight sample files with the local MiniLM model.*

[Installation](docs/installation.md) · [User guide](docs/quick-start.md) · [Architecture](docs/architecture.md) · [Development](CONTRIBUTING.md) · [Changelog](CHANGELOG.md)

## Quick Start

1. Choose `Haydar-Setup-x64.exe` or `haydar-win-x64.zip` from [GitHub Releases](https://github.com/sumitk-2908/haydar/releases). [Verify the package](docs/installation.md#verify-your-download) against its matching checksum.
2. Run the installer and launch **Haydar**, or extract the entire ZIP and run `haydar.exe`. Keep the executable with its `_internal` directory.
3. Review **Folders to search**. A new profile starts with **Documents** when available. Choose **Start indexing**. Haydar checks ripgrep, downloads the model and indexes the selected folders. Initial setup completes before search opens.
4. Type a query, use **↑** and **↓** to select a result, then press **F3** to preview it. Press **Enter** or double-click to open it. **Ctrl+Enter** reveals the file in Explorer. **Esc** closes the preview or hides the window.

Press **Ctrl+Tab** to switch search modes. **Tab** and **Shift+Tab** move between controls.

Windows releases are unsigned. Windows may show a SmartScreen warning. Compare the SHA-256 checksum with the official release before installing. The release also includes `SHA256SUMS.txt` for the packages, scripts and notices.

You can pause indexing and resume from saved batches. After setup, a background watcher tracks changes while the app runs. Use **Settings** to change folders, the hotkey or search preferences.

## What you can search

| Mode | Example | How it works |
| --- | --- | --- |
| Semantic | `working without internet` | A sentence-transformers model embeds the query. ChromaDB retrieves similar passages and Haydar shows the best match per file. |
| Keyword | `retry_queue` | ripgrep scans configured folders using a case-insensitive regular expression. Results show the first matching line per file. |

The index supports text, Markdown, CSV, source code, PDFs with extractable text and DOCX. [Optional OCR](docs/quick-start.md#image-text-search) adds text from PNG, JPEG and TIFF images. It requires a separate Tesseract installation. Keyword searches read files directly and follow ripgrep's ignore rules.

Search and indexing run locally. The [profile](docs/configuration.md) under `%USERPROFILE%\.haydar` contains extracted text, vectors, settings and logs. Setup downloads model files from Hugging Face. The packaged desktop app checks GitHub Releases for updates by default. Turn checks off in **Settings > Advanced**. See [network activity and removal](docs/configuration.md#network-activity).

## Engineering overview

| Design decision | Where to look |
| --- | --- |
| Keep setup and search responsive while files are processed | [Qt controller](src/haydar/ui/application.py) and [application service](src/haydar/application.py) |
| Resume interrupted scans without repeating completed work | [Indexing pipeline](src/haydar/indexer/engine.py), [SQLite cache](src/haydar/indexer/cache.py) and [lifecycle](src/haydar/lifecycle.py) |
| Coalesce rapid file edits before writing to the index | [Watcher queue](src/haydar/indexer/watcher.py) and [watcher tests](tests/test_watcher.py) |
| Support two search paths without loading a model for keyword-only queries | [Search implementation](src/haydar/search/hybrid.py) and [ranking tests](tests/test_hybrid_search.py) |

The [architecture guide](docs/architecture.md) traces a document through these components. The [benchmark guide](docs/performance.md) explains what the measurement scripts include.

## Run from source

In PowerShell at the repository root with Python 3.11 or newer installed, run the following commands.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev,ocr]"
python scripts/pull-rg.py
python -m haydar.gui_main
```

The optional CLI is available through `python -m haydar --help`. For testing, packaging and a guide to the repository, see [Contributing](CONTRIBUTING.md).

## Project information

[Known limitations](KNOWN_GAPS.md) · [Security reporting](SECURITY.md) · [Third-party notices](THIRD_PARTY_NOTICES.md) · [License](LICENSE)
