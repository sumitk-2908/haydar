# Configuration

Open **Settings** from the search window or tray and choose **Save changes**. Folder changes schedule a new crawl. The **Search** tab controls the default mode, hotkey, result limit and file watcher delay. **Appearance** controls opacity and window placement. **Advanced** contains the model, chunk settings, OCR status and exclusions.

## Profile ownership

Only one process can write to a profile. Launching the desktop app again activates its existing window. The CLI can still run keyword searches and display configuration while the desktop is open. Semantic search and commands that open the index, change settings, install OCR or uninstall Haydar require exclusive access. Choose **Quit** from the tray or press **Ctrl+C** in the watcher console first. For a hidden login watcher, use the reported PID to identify it in Task Manager. The legacy `watch --wait` option also reports a busy profile immediately.

Haydar holds an operating system lock on a file beside the profile, named `.haydar.writer.lock` for the default profile. The file can remain after exit. Windows releases the lock when the process exits. Each separate `HAYDAR_HOME` has its own lock.

Saving a change to the indexed folders or exclusions waits for the previous watcher and index job to stop. If they time out or the write fails, the previous settings stay in effect. Retry after resolving the reported issue. Leave `settings_revision` and lifecycle fields unchanged when editing JSON.

## Profile location

The default root is `%USERPROFILE%\.haydar`. To use a separate profile, set `HAYDAR_HOME` to a directory before starting the process. The directory itself becomes the root. An empty value uses the default.

| Path under the root | Contents |
| --- | --- |
| `config.json` | Preferences and persisted setup state |
| `db/active.json` | Active index generation and model, tokenizer, chunking and extraction settings |
| `db/` | Initial ChromaDB data and the SQLite file cache, `haydar_cache.db` |
| `db/generations/` | Rebuilt indexes, each with its own collection and file cache |
| `cache/` | Extracted text keyed by file content hash |
| `models/` | Downloaded embedding model files |
| `bin/` | Profile copy of ripgrep if provisioned during setup |
| `logs/haydar.log` | Diagnostic log |
| `ocr/` | Private OCR provisioning state, separate from a system Tesseract installation |
| `.indexing.lock` | Index writer lock file |

The profile may contain text from your documents. Treat it as private. Removing a folder or excluding a file immediately hides its results and clears the current selection. Haydar removes retired records from the active index and deletes cached text once no indexed file uses it. Interrupted cleanup retries on the next full crawl. This leaves the original documents in place. Database journals, free space and older backups can retain copies. Keep backups private and review the folder selection before restoring a profile.

## Network activity

Setup and **Repair / Rebuild** can contact Hugging Face to fetch the chosen model. The default is `sentence-transformers/all-MiniLM-L6-v2` at `1110a243fdf4706b3f48f1d95db1a4f5529b4d41`. Haydar checks the runtime files against pinned hashes before loading them locally. A missing or changed file blocks semantic search until you run repair. Custom repositories require your own review. The packaged app includes ripgrep. Setup can fetch a checksum-verified archive from GitHub when a private copy is needed.

In **Settings > Advanced**, clear **Check GitHub for updates at startup** and save. This sets `update_check_interval_hours` to `0` for future starts. Enabling checks restores the default 24-hour interval. `haydar-cli.exe update-check --force` requests one check even when automatic checks are off. The check fetches release metadata. Opening a release page or downloading an installer is a separate action.

Windows OCR uses a separately installed Tesseract and English language data. Obtaining them may require a network connection. Recognition runs locally. Haydar disables Hub and Chroma telemetry and does not send filenames, search queries or extracted content to the model or update services. Windows can still contact network shares and cloud storage for files you select. A document's associated app has its own network policy.

## Index health and removal

**Settings > Advanced** shows searchable and empty files separately, images waiting for OCR and the last complete enumeration of each folder. An unavailable folder retains its previous timestamp. Omission counts describe the latest scan across roots. They cover files the scanner encountered, so they exclude the contents of skipped directories. **Retry scan** checks the saved scope again. **Open log** shows local diagnostics. **Repair / Rebuild** verifies a replacement before switching.

**Clear index** asks for confirmation, exits Haydar and removes recognized index generations and extracted text. Settings, downloaded models, logs and original documents remain. On the next launch, review the folders and choose **Start indexing**. Clearing also discards rollback indexes. It does not delete independent backups.

`haydar-cli.exe uninstall --dry-run --remove-data` shows the target. `uninstall --remove-data` requires confirmation or `--yes`. It creates an unencrypted `haydar_backup_*.zip` on the Desktop or in the home directory before removal. Store the archive privately, especially if Windows syncs your Desktop. Backup failure stops removal. Mixed-use folders and redirected profiles need manual review. Use a dedicated directory with `HAYDAR_HOME`. Older PowerShell uninstallers deleted the default profile without a ZIP. The current `uninstall.ps1 -RemoveData` calls the installed CLI for the default profile and stops if the guarded command is unavailable. For a custom profile, use the CLI directly.

## Keyboard and accessibility

Use **Ctrl+Tab** to switch modes, **Up** or **Down** to select a result, **F3** to preview, **Enter** to open a document, **Ctrl+Enter** to reveal it and **Esc** to close the preview or window. **Ctrl+,** opens Settings. If Windows refuses a shortcut, use **Open Haydar** on the tray menu and choose another shortcut under **Search**. Haydar keeps the previous working registration when a replacement fails. Set Windows contrast and animation preferences before opening Haydar.

## Folder boundaries

Select directories by their full paths. Haydar combines duplicate and nested selections, compares whole Windows path components without regard to case, and skips the profile directory even when you set a custom `HAYDAR_HOME`. Removing the last folder leaves search empty. To keep only a subfolder, remove its parent and select the subfolder.

Haydar skips symbolic links and junctions that redirect paths. Select the target directory directly if you want it included. Network shares must be reachable when you add them. A disconnected share can remain selected. Opening cloud placeholders during search or indexing may cause Windows to download the files. Pin files locally if you need them offline.

Both modes respect folder and filename exclusions. Keyword also follows ripgrep's normal hidden-file, binary and ignore-file rules, including `.ignore`, `.rgignore` and applicable `.gitignore` files. An indexed file may therefore be absent from Keyword results.

## Verifying older indexes

After an upgrade, Haydar hides snippets keyed by the old prefix hash and verifies affected files during indexing. Progress appears in the indexing view. If interrupted, resume the crawl. Ordinary scans check size and modification time first. For edits that preserve both, quit the desktop app and run `.\haydar-cli.exe reindex --yes` from the program directory to read and hash all file contents again.

A completed CLI search exits with code 0, including a genuine miss or usable results with a warning. Search failures such as invalid regular expressions and failed initial indexing exit with code 1. For a pattern starting with a dash, use `.\haydar-cli.exe search -m keyword -- "-example"`.

## Editing JSON

Quit Haydar from the system tray and stop any separate watcher before editing. Back up `config.json` first. Change only the fields you need, leaving the lifecycle fields intact. The loader preserves unknown keys. Haydar preserves malformed JSON as `config.json.corrupt-<timestamp>` before loading defaults. Permission and other read errors stop loading and leave the file in place.

For example, merge these fields into an existing configuration to start in Keyword mode, return up to 15 files and disable automatic desktop update checks.

```json
{
  "default_search_mode": "keyword",
  "results_limit": 15,
  "update_check_interval_hours": 0
}
```

### Search and appearance

| Field | Default | Meaning |
| --- | --- | --- |
| `default_search_mode` | `"semantic"` | Initial GUI mode, `semantic` or `keyword`. The CLI defaults to semantic independently. |
| `results_limit` | `10` | Maximum number of files returned. The Settings control accepts 1–50. |
| `search_debounce_ms` | `180` | Delay after typing, from 0 to 10,000 milliseconds. |
| `hotkey` | `"<ctrl>+<space>"` | Global shortcut in pynput format. |
| `window_opacity` | `92` | Opacity percentage, from 50 to 100 in Settings. |
| `always_on_top` | `true` | Keep the floating search window above other windows. |
| `update_check_interval_hours` | `24.0` | Minimum time between automatic checks in the packaged app. Use `0` to disable them. |

### Indexing

| Field | Default | Meaning |
| --- | --- | --- |
| `folders` | Documents if available | List of folders to index and pass to keyword search. |
| `excluded_patterns` | Built-in list | Case-insensitive path component names or suffix patterns such as `*.egg-info`. A separate set of system directories is excluded at the drive root. |
| `size_limits` | Text 10 MiB, documents 100 MiB, images 20 MiB | From 1 byte to 1 GiB per file, keyed by `text`, `document` and `image`. Include all three keys when editing. |
| `embedding_model` | `"all-MiniLM-L6-v2"` | Sentence-transformers model used to embed passages and queries. |
| `chunk_size` | `224` | From 1 to 2,000 content tokens, capped at the model limit after reserving special tokens. |
| `chunk_overlap` | `34` | Repeated tokens between chunks. Use 0 to 200 tokens and keep this strictly smaller than `chunk_size`. |
| `embedding_batch_size` | `256` | Target of 1 to 4,096 chunks per batch. The engine ramps up in stages and splits large files into smaller writes before marking the file complete. |
| `watcher_debounce_seconds` | `0.5` | Delay before processing filesystem changes, from 0.05 to 60 seconds. |

The [configuration module](https://github.com/sumitk-2908/haydar/blob/master/src/haydar/config.py) lists extensions and default exclusions. After changing chunking or the embedding model, reprocess existing files. For an existing, ready profile, quit the desktop app, open PowerShell in the program directory and run `.\haydar-cli.exe reindex`. The command asks for confirmation. Changing models can require a download and a compatible vector dimension.

The previous 500/50 preset migrates to 224/34. Custom values remain in settings. Existing word-based indexes keep their active policy until you rebuild.

PDF and DOCX parsing and image OCR run in separate processes with a 20-second deadline. OCR itself has a 12-second timeout. Haydar limits PDFs to 500 pages, DOCX archive entries to 64 MiB combined, images to 24 million pixels, and expanded text to 4,194,304 characters. A file can produce up to 16,384 chunks. If a file exceeds a parsing budget, split it into smaller files or exclude it.

## Index recovery

Open **Settings → Advanced → Index health**. Save folder and model changes first. **Repair / Rebuild** reads the current selection and builds a separate index. The existing model and chunk settings stay active until Haydar verifies the new index. The startup recovery screen offers the same action for older profiles, interrupted writes and missing collections. A newer profile requires a compatible Haydar release.

Connect all selected drives and check that the profile is writable. Leave at least twice the current index size free, with a minimum of 32 MiB. Larger selections and model downloads can need more. If a folder is unavailable, reconnect it and retry. Ordinary catch-up preserves the unavailable folder's records and reconciles the folders it could finish scanning.

After quitting the desktop and any watcher, these optional commands work from the program directory.

| Command | Effect |
| --- | --- |
| `haydar-cli.exe reindex --yes` | Build and verify a replacement using the saved settings. |
| `haydar-cli.exe index-rollback` | Recheck and restore the previous verified generation within seven days. Current folders and exclusions still apply. |
| `haydar-cli.exe index-cleanup` | After confirmation, discard rollback eligibility and delete inactive generated indexes, including failed builds. |

Expiry disables rollback. It does not erase files. The initial database directly under `db/`, quarantined files and external backups are outside automatic cleanup. They can retain text from folders removed later. Keep the profile private and back it up before repair. Never remove a pending write record to bypass recovery.

### Managed fields

Haydar writes these values automatically.

- `config_format_version` tracks the JSON format. `schema_version` tracks the index format. A newer configuration format is rejected to prevent accidental rewrites.
- `folders_configured` records a saved selection. `search_ready` records verified prerequisites. The desktop also requires `initial_index_state` to reach `complete` before leaving setup. `initialized` mirrors `search_ready` for older versions.
- `initial_index_state` moves through `not_started`, `running`, `paused`, `cancelled`, `failed` or `complete`. `initial_index_pause_reason` distinguishes a user pause from an interruption. `initial_index_error` records a failure.
- `last_update_check`, `update_check_snoozed_until` and `last_seen_version` control update notifications and the What's New notice.
