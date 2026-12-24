# Haydar

Haydar searches the contents of files on Windows. Press **Ctrl+Space**, type what you remember, and open a result or read it in the preview pane.

| What you remember | Mode | Example |
| --- | --- | --- |
| The subject of a document | **Semantic** ranks indexed passages by meaning. | `working without internet` |
| A phrase, error message or function name | **Keyword** runs a case-insensitive ripgrep pattern against files on disk. | `retry_queue` |

## Start here

1. [Install Haydar](installation.md) using the Windows installer or portable ZIP.
2. Check the selected folders. Haydar starts with **Documents** when available, downloads the model and finishes the first index before opening search.
3. [Try a search](quick-start.md), preview a match with **F3** and double-click it to open the file.

Search runs on your computer. Haydar stores extracted text, the index and settings in your [local profile](configuration.md). First setup needs network access for the model. The packaged desktop app also checks GitHub Releases for updates unless you disable that setting.

## Explore the implementation

- [Architecture](architecture.md) follows a file from discovery to a search result and explains how interrupted work resumes.
- [Performance](performance.md) distinguishes extraction benchmarks from end-to-end measurements.
- [Contributor guide](https://github.com/sumitk-2908/haydar/blob/master/CONTRIBUTING.md) covers source setup, automated checks and packaging.
