# Quick start

## Choose folders and finish setup

[Install Haydar or extract the portable ZIP](installation.md#download-and-run), then run `haydar.exe`.

1. Review **Folders to search** and select at least one folder. On a fresh profile, Haydar selects **Documents** if it can find it. You can include Desktop, Downloads or another folder.
2. Choose **Start indexing**. Haydar checks keyword search, downloads the embedding model if needed, indexes the selected files and warms up search. The floating window opens after this initial setup finishes.
3. To stop during indexing, select **Pause** and wait for **Setup paused**. Choose **Resume Setup** to continue, or **Close** and resume on the next launch. Completed batches stay on disk.

A cancelled or paused first index waits for **Resume Setup**. If setup fails, **Retry** repeats the failed stage. For an incompatible or damaged index, choose **Repair / Rebuild**. Keep the selected drives connected during repair. [Index recovery](configuration.md#index-recovery) explains space requirements and how to restore a previous index.

After setup, the background watcher picks up changes while Haydar is running. Open **Settings → Folders** to change the selection. **Save changes** schedules another crawl.

## Find a file by title

Type all or part of an indexed filename in either search mode. For example, `fruit` finds `Fruit.txt`, `Fruit basket.docx` and `Summer Fruit Notes.pdf` even if their contents never mention fruit. Haydar ignores capitalization and ranks exact filenames first. Include the extension to narrow the search to a specific filename.

## Try both search modes

Save a text file containing *Keep edits in a local queue when the network drops* in a watched folder. Give the watcher time to index it.

- In **Semantic**, try `working without internet`. This mode ranks indexed passages by similarity, so the words in the query can differ from the text on disk.
- Switch to **Keyword** and enter `local queue`. This mode searches files directly with ripgrep. It ignores letter case and accepts regular expressions. To search for a literal period, use `\.`.

Keyword search does not query the text extracted from PDFs, Word documents or images. Use Semantic for that content. Both modes honor folder and filename exclusions. Index size limits apply to Semantic. Keyword also follows ripgrep's hidden-file and ignore rules.

## Navigate and preview

| Shortcut | Action |
| --- | --- |
| **Ctrl+Space** | Show or hide Haydar with the default global shortcut. |
| **↑** or **↓** | Select the previous or next result. |
| **F3** | Toggle the selected file's preview. |
| **Ctrl+Tab** | Switch between Keyword and Semantic. |
| **Tab** or **Shift+Tab** | Move focus forward or backward between controls. |
| **Space** | Activate a focused button or insert a space in the query. |
| **Enter**, **Numpad Enter** or **Double-click** | Open a result with its Windows application. |
| **Ctrl+Enter** | Select the file in Explorer. |
| **Ctrl+,** | Open Settings. |
| **Esc** | Close the preview first, then hide the search window. |

Click **Preview** on a result to open a read-only pane on the right. Drag the divider to resize it. Click another row or use the arrow keys in the results list to switch files. PDF and DOCX previews show extracted text. Long text previews are truncated and documents over 20 MiB exceed the preview limit. Choose **Open file** to see the original.

To stop the app and its watcher, choose **Quit** from the system tray.

## Image text search

Automatic installation of the OCR engine is **not available in this build**. Image recognition is optional. Your images are never uploaded for recognition.

1. Follow the [Tesseract installation guide](https://tesseract-ocr.github.io/tessdoc/Installation.html) for Windows. Use Tesseract 4 or newer with English language data and the default installation location.
2. Quit Haydar from the tray and reopen it. Check **Settings → Advanced** for OCR readiness.
3. Previously deferred images can be processed on the next indexing pass without a full reindex. If the status band shows **Install OCR** after you have installed the engine, that action can detect it and start the image catch-up.

## Optional command line

For automation, open PowerShell in the installation or extracted folder. Run the following commands individually after setup.

```powershell
.\haydar-cli.exe status
.\haydar-cli.exe search "working without internet"
.\haydar-cli.exe search "local queue" --mode keyword --limit 20
.\haydar-cli.exe config
.\haydar-cli.exe ocr status
```

Use `ocr backfill` to process deferred images with a working engine. The `update-check` command queries GitHub Releases. Use `--help` on a command to see its options.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Model download stopped | Reconnect to the internet and select **Retry**. Use **View log** for details. |
| Missing results | Check **Settings → Folders**, the selected search mode and the [indexing limits](configuration.md). |
| Background indexing stopped | Use **Resume** for a paused job or **Retry** for a failed job when offered in the status band. |
| Shortcut conflict | Open Haydar from the system tray and change the hotkey in **Settings → Search**. |
| Rebuild required after upgrade | Keep a matching profile backup, check free space and follow [upgrade and recovery](compatibility.md#upgrading-and-recovering). |
| Image text missing | Check the Tesseract executable and English data, then [backfill deferred images](compatibility.md#optional-ocr). |

Diagnostic logs are in `%USERPROFILE%\.haydar\logs\haydar.log` by default.
