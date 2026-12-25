# Compatibility and recovery

This is the proposed support policy for Haydar 1.x. The current development build is a beta. Keep a backup before trying a candidate.

## Supported use

Haydar targets Windows 10 and 11 x64. The per-user installer and portable ZIP share the same profile by default. Quit the tray app before switching builds or running maintenance commands. Keep the entire extracted folder together.

Within 1.x, documented CLI command names, arguments and exit meanings should continue to work. New optional arguments may be added. A breaking change requires a major version and a migration guide. Human-readable tables, internal SQLite tables, Chroma collections and cache files can change. Avoid parsing or editing them.

| Command | Expected behavior |
| --- | --- |
| `haydar-cli.exe init --folders DIR --yes` | Configure the selected folder and build the initial index. The first setup may download model files. |
| `search QUERY --mode semantic --limit 10` | Rank by meaning in the available index. Limits range from 1 to 50. Changes to the model and index can change ranking. |
| `search PATTERN --mode keyword` | Search with a case-insensitive ripgrep pattern. Escape regular expression characters for literal matches. |
| `status`, `config`, `ocr-status` | Inspect readiness, settings and optional OCR support. |
| `update-check` | Check stable releases subject to the configured interval. Use `--force` for a one-time check even if automatic checks are disabled. |
| `reindex --yes` | Build and verify a replacement index. Allow space for both generations. |
| `index-rollback` | Switch to a compatible verified fallback when available. Current folder restrictions remain in force. |

Exit 0 includes successful searches with no matches and declined prompts. Operational failures normally return 1. CLI argument parsing errors return 2. Treat any nonzero exit as a failed command. See `--help` for the complete option list.

## Upgrading and recovering

1. Quit the application and stop any command-line watcher. Back up the complete profile, normally `%USERPROFILE%\.haydar`, and keep the matching app version. The profile contains sensitive extracted text. Store the backup privately.
2. Install the new version. Review the selected folders and exclusions. Keep the backup until you have verified results and a restart. Newer unsupported formats require a compatible version of Haydar.
3. If prompted, rebuild once. Haydar rereads the selected files and computes embeddings again. The [10k reference run](performance.md#native-windows-measurements-25-december-2026) took about 90 seconds for short files. PDF and OCR collections can take considerably longer.
4. If interrupted, reopen Haydar and follow the recovery prompt. Check free disk space, model availability and folder access. A compatible fallback normally expires after seven days. Running `index-cleanup` removes that option.
5. If rollback would restore sensitive or removed content, keep the current restrictions and rebuild instead. To recover an older application, restore its matching pre-upgrade profile separately. Reapply current restrictions before searching. Never open a migrated profile with an incompatible older executable.

Automatic update checks can be disabled in **Settings → Advanced**. Candidate releases are excluded from stable prompts. Downloads and installation require separate actions. See [network activity](configuration.md#network-activity) and [unsigned package verification](installation.md).

## Optional OCR

Install Tesseract and English language data separately. Ensure `tesseract --list-langs` includes `eng` and restart Haydar. Check `haydar-cli.exe ocr-status`, then run `haydar-cli.exe ocr backfill` to process deferred images. If the executable is missing, check its installation and PATH. If English is missing, install the English data for that engine. Automatic native engine installation remains unavailable.
