# Security Policy

## Supported versions

Only the latest published release receives security fixes. Its support window ends when the next release replaces it. Older releases and development snapshots receive no separate fixes.

## Files and local data

A document in a selected folder can come from email, a shared drive or another person. Treat imported files as untrusted. Parsing PDFs, Office documents and images invokes third-party code. Parser limits reduce resource use but do not provide a security sandbox. Keep Windows, document readers and any separately installed Tesseract up to date.

Search results and previews display plain text or escaped excerpts. Opening a supported document invokes its Windows association. That application may run active content or use the network. Haydar reveals scripts, shortcuts and unknown file types in Explorer. Use **Ctrl+Enter** to reveal any result without opening the document.

The local profile contains paths, extracted text, embeddings, indexing state and logs. It relies on the permissions of the Windows account. Use a dedicated private folder outside synced or shared storage. Protect backups like the originals. Index cleanup does not securely erase filesystem history or remove separate backups. Older logs can contain paths and exception text. Review any material before sharing it. Haydar does not upload diagnostics automatically.

## Network and distribution

- Setup or explicit repair may contact Hugging Face. The default MiniLM snapshot has a fixed commit and SHA-256 checks for the tokenizer, configuration, pooling and weights in `src/haydar/models.py`. Custom model repositories require separate review.
- Packaged builds include ripgrep. When provisioning it, Haydar verifies the archive against SHA-256 pins in `src/haydar/ripgrep.py` before extraction. Review the release and update pins together with the version.
- Automatic update checks query GitHub Releases. Disable them in **Settings > Advanced**. Optional Windows OCR requires a separate Tesseract installation. See [network controls](docs/configuration.md#network-activity).
- The Windows executables are unsigned. Verify the published SHA-256 before installation. A checksum from the same release can detect accidental damage but cannot establish publisher identity if that release is compromised.

## Reporting a vulnerability

Please **do not** open a public GitHub issue for security reports.

Instead, report privately via GitHub's
[private vulnerability reporting](https://github.com/sumitk-2908/haydar/security/advisories/new)
(Security → Report a vulnerability). Include:

- affected version and platform,
- a description and, ideally, a minimal reproduction,
- the impact you observed.

We aim to acknowledge reports within a few days and will coordinate a fix and
disclosure timeline with you.
