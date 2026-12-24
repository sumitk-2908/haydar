# Architecture

Haydar has two entry points into the same local profile. The desktop application owns a Qt event loop and background workers. The command line runs operations such as searching and rebuilding the index without starting the desktop controller.

## Entry points and responsibilities

Paths below are relative to `src/haydar/`.

| Module | Responsibility |
| --- | --- |
| `gui_main.py` | Configure Windows display handling and logging, load the profile and start the GUI. |
| `ui/application.py` | Manage single-instance activation, setup and search windows, tray actions and worker lifetimes. |
| `ownership.py` | Hold a per-profile OS lock across startup, recovery, jobs and store lifetimes. Internal workers share ownership. |
| `application.py` | Coordinate setup, the shared vector store, index jobs and the watcher independently of Qt. |
| `__main__.py` and `cli.py` | Expose Typer commands and render output with Rich. |
| `config.py` and `lifecycle.py` | Resolve data paths, migrate and save JSON, and manage indexing state transitions. |
| `indexer/` | Discover files, extract text, persist file metadata, coordinate jobs and handle filesystem events. |
| `search/` | Provide search, vector storage, text previews, status snapshots and freshness estimates. |

UI code uses the search interfaces for access to index data. For example, `ui/preview.py` schedules a worker and renders images with Qt. `search/preview.py` handles text and calls the document extractor for PDF and DOCX. The [Qt lifecycle tests](https://github.com/sumitk-2908/haydar/blob/master/tests/test_qt_lifecycle.py) check for direct UI imports of indexer internals.

## First launch

1. `SetupCoordinator` looks for ripgrep in the package, the profile and the source tree, in that order. If a download is necessary, `ripgrep.py` verifies the archive against a pinned SHA-256 before extraction. Setup runs a version probe on the resolved executable.
2. Setup prepares the requested embedding model, checks that it can embed text and tests the ChromaDB collection. It then persists `search_ready`.
3. The desktop controller keeps the setup window open during the initial crawl. It can reuse the verified store during indexing and warm-up. The search window opens after the initial index reaches `complete`.
4. On later launches a ready, complete profile goes straight to search. An explicit user pause waits for **Resume Setup**. The lifecycle distinguishes that pause from an interrupted process.

The CLI checks prerequisites separately. A CLI search can run against a partial index and reports the incomplete state.

## From a file to a search result

Consider a change to `Design/Offline sync.md`.

1. **Discovery.** A crawl prunes excluded paths and compares file size and modification time with the SQLite file cache. The cache also records a crawl generation to track which paths were seen.
2. **Extraction.** Workers check file limits, stream the entire file through SHA-256 with the extension, extraction version and applicable OCR settings, extract text and split it into overlapping word spans. The default is 500 words with 50 words of overlap. Images awaiting OCR receive a separate disposition so a later backfill can target them.
3. **Commit.** The engine groups work into batches. Chunk targets ramp from 64 to 128 to 256, subject to the configured limit. A byte limit also triggers a flush. Within the owning process, crawls and watcher writes serialize from extraction through commit. Each batch also takes the legacy index lock, applies vector changes, then commits cache rows in SQLite. If the cache write fails the job reports failure. The two stores do not share a database transaction.
4. **Reconciliation.** After a completed crawl, stale entries under the scanned roots are removed. A partial crawl skips this step because an unseen file may still exist.
5. **Subsequent edits.** Watchdog sends events to a bounded queue. It coalesces pending writes by path and passes them to a serialized writer. A queue overflow can request a catch-up scan.

## Query paths

### Semantic

`HybridSearch` uses an injected store or creates `VectorStore` on demand. It starts with three times the result limit from the cosine-distance collection and requests more candidates within a bounded budget when filtering or deduplication leaves too few files. It converts distances to scores, keeps the best chunk per file and builds snippets from the stored passages. Scores indicate similarity and are not probabilities.

### Keyword

Haydar invokes ripgrep with `--json` and `--ignore-case` over the configured folders. It parses match events, keeps the first line per path and streams snapshots in arrival order. A keyword query does not use the vector store or the extraction cache.

The search window invalidates the selection on each edit or mode change. It sends the request ID with each queued search and discards obsolete batches, errors, warnings and cancellations. Enter opens the current result and Ctrl+Enter reveals it. Both actions wait for a fresh selection. Ctrl+Tab switches modes while Tab follows the focus order. Preview requests also have their own IDs, so a slow file read cannot replace a newer selection.

See [Configuration](configuration.md) for paths and limits and [Performance](performance.md) for the measurement procedure.
