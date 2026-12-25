"""
Haydar CLI -- powered by Typer.

An optional expert interface over the same services `haydar.exe` uses. It is not
required for first run, OCR installation, or recovery.

Commands:
    haydar init        Initialize Haydar, select folders, run first index
    haydar search      Search files (opens UI if no query, CLI if query given)
    haydar watch       Start background file watcher daemon
    haydar status      Show index statistics
    haydar config      Show or edit configuration
    haydar reindex     Force a full re-index of all folders
    haydar ocr         Install, inspect, and backfill image text recognition
"""

from __future__ import annotations

import logging
import os
from contextlib import nullcontext
from functools import wraps
from pathlib import Path

import typer
from rich import print as rprint
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.progress import BarColumn, Progress, TextColumn
from rich.table import Table

from haydar import __version__
from haydar.config import (
    DB_DIR,
    HAYDAR_DIR,
    ConfigFormatError,
    HaydarConfig,
    _default_folders,
)
from haydar.ocr import (
    TesseractInfo,
    TesseractStatus,
    detect_tesseract,
    get_install_instructions,
)

logger = logging.getLogger(__name__)
console = Console()

app = typer.Typer(
    name="haydar",
    help="Haydar -- Find any file by what it contains, not what it's named.",
    add_completion=False,
    rich_markup_mode="rich",
    no_args_is_help=True,
)


def _profile_command(command):
    """Acquire before loading lifecycle state, including legacy watch launches."""
    from haydar.ownership import ProfileBusy, profile_writer

    @wraps(command)
    def run(*args, **kwargs):
        name = command.__name__
        independent = (
            (name == "search" and (kwargs.get("query") is None or kwargs.get("mode") == "keyword"))
            or (name == "show_config" and all(v is None for v in kwargs.values()))
            or (name == "uninstall" and kwargs.get("dry_run"))
        )
        try:
            with nullcontext() if independent else profile_writer(f"haydar {name}"):
                if not independent and name != "uninstall":
                    from haydar.config import CURRENT_SCHEMA_VERSION
                    from haydar.search.generations import manifest, problem

                    config = HaydarConfig.load()
                    if config.schema_version > CURRENT_SCHEMA_VERSION:
                        raise ConfigFormatError("This index is newer than Haydar. Install the newer version.")
                    if name not in ("reindex", "status"):
                        manifest()
                    if name in ("init", "watch", "search", "ocr") and (
                        config.schema_version < CURRENT_SCHEMA_VERSION
                        or (DB_DIR / "active.json").exists()
                        or (DB_DIR / "pending.json").exists()
                        or (DB_DIR / "chroma.sqlite3").exists()
                    ):
                        issue = problem(config)
                        if issue:
                            raise ConfigFormatError(f"{issue} Run haydar-cli.exe reindex --yes.")
                return command(*args, **kwargs)
        except (ProfileBusy, ConfigFormatError, OSError, ValueError, RuntimeError) as exc:
            _fail(exc)

    return run


def _banner() -> None:
    """Print the Haydar banner."""
    rprint(
        Panel.fit(
            "[bold cyan]Haydar[/bold cyan]  "
            f"[dim]v{__version__}[/dim]\n"
            "[dim]Fast, local semantic file search[/dim]",
            border_style="cyan",
        )
    )


# -- haydar init ----------------------------------------------------------------


@app.command()
@_profile_command
def init(
    folders: list[str] | None = typer.Option(
        None,
        "--folders", "-f",
        help="Folders to index. If not specified, uses defaults with interactive confirmation.",
    ),
    yes: bool = typer.Option(
        False,
        "--yes", "-y",
        help="Skip interactive prompts and accept defaults.",
    ),
) -> None:
    """Initialize Haydar -- select folders and run the first index."""
    _banner()

    config = HaydarConfig.load()

    from haydar.config import validate_folder

    if folders:
        if not config.folders_configured and not config.search_ready:
            config.folders = []
        for folder in folders:
            try:
                config.folders.append(validate_folder(folder))
            except ValueError as exc:
                _warning(f"Skipping {exc}")
        config.folders = config.roots()
    elif not config.folders and not config.folders_configured and not config.search_ready:
        config.folders = _default_folders()

    if not config.folders:
        _fail(Exception("No folders are configured for indexing."))

    from haydar.lifecycle import IndexLifecycle

    lifecycle = IndexLifecycle(config)
    config.ensure_dirs()
    lifecycle.mark_folders_configured(config.folders)

    rprint(f"[green]>[/green] Config saved to [dim]{HAYDAR_DIR}[/dim]")
    rprint(f"[green]>[/green] Database at [dim]{DB_DIR}[/dim]\n")

    # Setup provisions search readiness; the crawl is a separate, resumable job.
    try:
        from haydar.setup import SetupCoordinator

        rprint("[dim]Downloading embedding model (~80 MB); first run only, this may take a minute...[/dim]")
        _print_init_ocr_status(detect_tesseract())

        with console.status("[cyan]Preparing search...") as status:
            def report(event) -> None:
                status.update(f"[cyan]{escape(event.message)}")

            SetupCoordinator(config).prepare_search(progress_callback=report)
        rprint("[green]+[/green] Search prerequisites verified.\n")
    except Exception as exc:
        if not getattr(exc, "hint", None):
            exc.hint = "Your configuration was saved. Run `haydar-cli.exe init` again to retry."
        _fail(exc)

    rprint("[bold]Starting initial index...[/bold]\n")
    try:
        from haydar.indexer.engine import IndexingEngine, JobControl, JobOutcome

        control = JobControl()
        with IndexingEngine(config, allow_download=False) as engine, Progress(
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TextColumn("({task.completed}/{task.total})"),
            console=console,
        ) as progress:
            task = progress.add_task("[cyan]Indexing files...", total=None)

            def on_progress(completed: int, total: int) -> None:
                progress.update(task, completed=completed, total=total or None)

            lifecycle.transition("running")
            snapshot = engine.run_job(
                control=control, progress_callback=on_progress
            )

        if snapshot.outcome is JobOutcome.COMPLETE:
            lifecycle.transition("complete")
        elif snapshot.outcome is JobOutcome.FAILED:
            lifecycle.transition("failed", error=snapshot.error_message)
        elif snapshot.outcome is JobOutcome.CANCELLED:
            lifecycle.transition("cancelled")

        if snapshot.outcome is not JobOutcome.COMPLETE:
            raise RuntimeError(snapshot.error_message or "Indexing did not complete.")
        rprint("")
        _print_index_stats(snapshot.to_stats())
        if snapshot.ocr_deferred:
            rprint(
                f"\n[yellow]{snapshot.ocr_deferred} image(s) are waiting for OCR.[/yellow]"
            )
            rprint("[dim]Install Tesseract 4+ with English data, then run haydar-cli.exe ocr-status.[/dim]")
        rprint("\n[green bold]+ Haydar is ready![/green bold]")
        rprint("[dim]Launch [bold]haydar.exe[/bold] for the floating search window.[/dim]")
        rprint("[dim]Run [bold]haydar-cli.exe search 'query'[/bold] to search from here.[/dim]")
    except Exception as exc:
        if not getattr(exc, "hint", None):
            exc.hint = "Run this command again to resume indexing."
        _fail(exc)


# -- haydar search --------------------------------------------------------------


@app.command()
@_profile_command
def search(
    query: str | None = typer.Argument(
        None,
        help="Search query. If omitted, opens the floating search UI.",
    ),
    limit: int | None = typer.Option(
        None,
        "--limit", "-n",
        help="Maximum number of results to display.",
    ),
    mode: str = typer.Option(
        "semantic",
        "--mode", "-m",
        help="Search mode: 'semantic' (meaning-based) or 'keyword' (case-insensitive ripgrep pattern).",
    ),
) -> None:
    """Search your files -- by content, semantically."""
    if query is None:
        from haydar.ui.window import launch_search_window

        launch_search_window(HaydarConfig.load())
        return

    config = HaydarConfig.load()
    _check_ready(config)

    if limit is not None and not 1 <= limit <= 50:
        _fail(ValueError("Search limit must be between 1 and 50."))
    if limit is None:
        limit = config.results_limit

    if mode not in ("semantic", "keyword"):
        _fail(Exception(f"Search mode '{mode}' is invalid. Use 'semantic' or 'keyword'."))

    # A partial index is a valid state to search: results improve as the crawl
    # commits more batches.
    if config.initial_index_state not in ("complete",):
        rprint(
            f"[dim]Note: initial indexing is {config.initial_index_state}; "
            "results cover indexed files only.[/dim]"
        )

    # CLI search
    try:
        from haydar.search.hybrid import HybridSearch, SearchError

        searcher = HybridSearch(config)

        results = []
        for event in searcher.events(query, limit, mode):
            if event.status == "error":
                raise SearchError(event.error)
            if event.status == "complete":
                results = event.results
                if event.warnings:
                    _warning("Some paths could not be searched. " + event.warnings[0])

        if not results:
            rprint(f"\n[yellow]No results found for '{escape(query)}'[/yellow]")
            raise typer.Exit(0)

        rprint(f"\n[bold]Results for:[/bold] [cyan]{escape(query)}[/cyan]\n")

        table = Table(show_header=True, header_style="bold cyan", show_lines=True)
        table.add_column("#", style="dim", width=3)
        table.add_column("File", style="bold")
        table.add_column("Path", style="dim")
        table.add_column("Snippet", max_width=60)
        table.add_column("Score", justify="right", style="green")

        for i, result in enumerate(results, 1):
            table.add_row(
                str(i),
                escape(result.filename),
                escape(result.folder),
                escape(result.snippet),
                f"{result.score:.2f}" if result.score is not None else "Unknown",
            )

        console.print(table)

    except Exception as exc:
        _fail(exc)


# -- haydar watch ---------------------------------------------------------------


@app.command()
@_profile_command
def watch(
    install_autostart: bool = typer.Option(
        False,
        "--install-autostart",
        help="Install Haydar watcher to run automatically on Windows startup.",
    ),
    wait: bool = typer.Option(
        False,
        "--wait",
        help="Legacy option. An active profile owner must exit before watch can start.",
    ),
) -> None:
    """Start the background file watcher daemon."""
    config = HaydarConfig.load()
    _check_ready(config)

    if install_autostart:
        try:
            from haydar.indexer.watcher import install_autostart as _install

            _install()
            rprint("[green]+[/green] Autostart installed. Haydar watcher will run on login.")
        except Exception as exc:
            _fail(exc)
        return

    from haydar.lifecycle import IndexLifecycle

    lifecycle = IndexLifecycle(config)
    if not lifecycle.is_watcher_eligible:
        # Waiting while owning the profile would prevent anyone from finishing it.
        rprint(f"[yellow]The initial index is {config.initial_index_state}; "
               "the watcher cannot start yet.[/yellow]")
        rprint("[dim]Launch haydar.exe to finish indexing.[/dim]")
        raise typer.Exit(1)

    _banner()
    rprint("[bold]Starting file watcher...[/bold]")
    rprint(f"[dim]Watching {len(config.folders)} folder(s). Press Ctrl+C to stop.[/dim]\n")

    for folder in config.folders:
        rprint(f"  [cyan]*[/cyan]  {escape(folder)}")
    rprint("")

    try:
        from haydar.indexer.watcher import FileWatcher
        watcher = FileWatcher(config)
        watcher.start(blocking=True)
    except KeyboardInterrupt:
        rprint("\n[yellow]Watcher stopped.[/yellow]")
    except Exception as exc:
        _fail(exc)


# -- haydar status --------------------------------------------------------------


@app.command()
@_profile_command
def status() -> None:
    """Show setup readiness, index progress, watcher eligibility, and OCR state."""
    config = HaydarConfig.load()
    _banner()

    from haydar.lifecycle import IndexLifecycle

    lifecycle = IndexLifecycle(config)

    rprint("[bold]Readiness:[/bold]")
    rprint(f"  [dim]Folders configured:[/dim]  {'yes' if config.folders_configured else 'no'}")
    rprint(f"  [dim]Search ready:[/dim]        {'yes' if config.search_ready else 'no'}")
    rprint(f"  [dim]Initial index:[/dim]       {config.initial_index_state}")
    if config.initial_index_error:
        rprint(f"  [dim]Last error:[/dim]          {escape(config.initial_index_error)}")
    rprint(
        f"  [dim]Watcher eligible:[/dim]    "
        f"{'yes' if lifecycle.is_watcher_eligible else 'no'}"
    )

    if not config.search_ready:
        rprint("\n[yellow]Search components are not ready yet.[/yellow]")
        rprint("[dim]Launch haydar.exe to finish setup.[/dim]")
        raise typer.Exit(0)

    from haydar.search.generations import problem
    from haydar.search.generations import status as index_health

    issue = problem(config)
    if issue:
        rprint(f"[yellow]{escape(issue)} Run haydar-cli.exe reindex --yes.[/yellow]")
        return
    rprint(escape(index_health(config)))
    try:
        from haydar.search.store import VectorStore

        store = VectorStore(config)
        stats = store.get_stats()
        rprint("")
        _print_index_stats(stats)
    except Exception as exc:
        _fail(exc)

    try:
        from haydar.indexer.cache import FileCache

        cache = FileCache()
        try:
            dispositions = cache.count_by_disposition()
        finally:
            cache.close()
        deferred = dispositions.get("ocr_deferred", 0)
        if deferred:
            rprint(f"\n[yellow]{deferred} image(s) are waiting for OCR.[/yellow]")
            rprint("[dim]Install Tesseract 4+ with English data, then run haydar-cli.exe ocr-status.[/dim]")
    except Exception:
        logger.debug("Could not read cache dispositions", exc_info=True)

    info = detect_tesseract()
    rprint("\n[bold]OCR:[/bold]")
    if info.status is TesseractStatus.FOUND:
        rprint(f"  [green]ready[/green] ({escape(info.version or 'unknown')})")
    else:
        rprint(f"  [dim]{escape(info.status.value)}[/dim]")

    rprint("\n[bold]Config:[/bold]")
    rprint(f"  [dim]Model:[/dim]     {config.embedding_model}")
    rprint(f"  [dim]Hotkey:[/dim]    {config.hotkey}")
    rprint(f"  [dim]Debounce:[/dim]  {config.watcher_debounce_seconds}s")
    rprint("\n[bold]Folders:[/bold]")
    for folder in config.folders:
        rprint(f"  [cyan]>[/cyan]  {escape(folder)}")


# -- haydar config --------------------------------------------------------------


@app.command(name="config")
@_profile_command
def show_config(
    add_folder: str | None = typer.Option(
        None,
        "--add-folder",
        help="Add a folder to the index list.",
    ),
    remove_folder: str | None = typer.Option(
        None,
        "--remove-folder",
        help="Remove a folder from the index list.",
    ),
    set_hotkey: str | None = typer.Option(
        None,
        "--set-hotkey",
        help="Set the global hotkey (pynput format, e.g., '<ctrl>+<space>').",
    ),
    set_model: str | None = typer.Option(
        None,
        "--set-model",
        help="Set the embedding model name.",
    ),
) -> None:
    """View or modify Haydar configuration."""
    config = HaydarConfig.load()

    changed = False

    if add_folder:
        from haydar.config import contains, validate_folder

        try:
            folder_str = validate_folder(add_folder)
        except ValueError as exc:
            _fail(exc)
        if not any(contains(root, folder_str) for root in config.roots()):
            config.folders.append(folder_str)
            rprint(f"[green]+[/green] Added: {folder_str}")
            changed = True
        else:
            rprint(f"[yellow]Already indexed: {folder_str}[/yellow]")

    if remove_folder:
        from haydar.config import identity
        folder_str = next((f for f in config.folders if identity(f) == identity(remove_folder)), "")
        if folder_str:
            config.folders.remove(folder_str)
            rprint(f"[green]+[/green] Removed: {folder_str}")
            changed = True
        else:
            rprint(f"[yellow]Not in index: {remove_folder}[/yellow]")

    if set_hotkey is not None:
        config.hotkey = set_hotkey.strip()
        changed = True

    if set_model is not None:
        config.embedding_model = set_model.strip()
        changed = True

    if changed:
        config.settings_revision += 1
        config.save()
        if add_folder or remove_folder:
            from haydar.indexer.engine import IndexingEngine, maintenance_due
            if maintenance_due(config):
                try:
                    with IndexingEngine(config) as engine:
                        engine.purge_scope()
                except Exception as exc:
                    _fail(RuntimeError(f"Settings saved. Index cleanup pending. {exc}"))
        rprint("[dim]Config saved.[/dim]")
    else:
        from haydar.config import CONFIG_PATH

        _banner()
        rprint(f"[bold]Config file:[/bold] [dim]{escape(str(CONFIG_PATH))}[/dim]")
        rprint(f"  [dim]Embedding model:[/dim]  {config.embedding_model}")
        rprint(f"  [dim]Hotkey:[/dim]           {config.hotkey}")
        rprint(f"  [dim]Chunk size:[/dim]       {config.chunk_size} tokens")
        rprint(f"  [dim]Chunk overlap:[/dim]    {config.chunk_overlap} tokens")
        rprint(f"  [dim]Debounce:[/dim]         {config.watcher_debounce_seconds}s")
        rprint(f"\n[bold]Folders ({len(config.folders)}):[/bold]")
        for folder in config.folders:
            rprint(f"  [cyan]>[/cyan]  {escape(folder)}")
        rprint("\n[bold]Size limits:[/bold]")
        for category, limit in config.size_limits.items():
            rprint(f"  [dim]{category}:[/dim]  {limit // (1024 * 1024)} MB")
        rprint("\n[bold]Excluded patterns:[/bold]")
        rprint(f"  [dim]{', '.join(config.excluded_patterns[:8])}...[/dim]")


# -- haydar reindex -------------------------------------------------------------


@app.command()
@_profile_command
def reindex(
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation."),
) -> None:
    """Force a full re-index of all configured folders."""
    from haydar.config import CURRENT_SCHEMA_VERSION
    from haydar.search.generations import problem, rebuild

    config = HaydarConfig.load()
    if (not config.search_ready and config.schema_version == CURRENT_SCHEMA_VERSION
            and not problem(config)):
        _check_ready(config)
    if not yes and not typer.confirm("Build and verify a new index?", default=True):
        raise typer.Exit(0)
    try:
        with Progress() as progress:
            task = progress.add_task("Rebuilding index...", total=None)
            snapshot = rebuild(config, progress_callback=lambda done, total: progress.update(
                task, completed=done, total=total or None))
        _print_index_stats(snapshot.to_stats())
        rprint("[green bold]+ Re-index complete![/green bold]")
    except Exception as exc:
        _fail(exc)


@app.command("index-rollback")
@_profile_command
def index_rollback():
    """Restore the verified fallback without changing folder preferences."""
    from haydar.search.generations import rollback

    try:
        rollback(HaydarConfig.load())
    except Exception as exc:
        _fail(exc)


@app.command("index-cleanup")
@_profile_command
def index_cleanup():
    """Discard fallback and abandoned generated indexes."""
    from haydar.search.generations import cleanup

    if typer.confirm("Remove all inactive generated indexes?", default=False):
        cleanup()


# -- haydar ocr -----------------------------------------------------------------

ocr_app = typer.Typer(
    name="ocr",
    help="Install, inspect, and backfill image text recognition.",
    no_args_is_help=True,
)
app.add_typer(ocr_app)


def _render_ocr_readiness(info: TesseractInfo) -> None:
    """Print one line describing current OCR readiness."""
    version = escape(info.version or "unknown")
    path = escape(info.path or "unknown")
    if info.status is TesseractStatus.FOUND:
        rprint(f"[green]Ready:[/green] Tesseract {version} at {path}.")
    elif info.status is TesseractStatus.PYTHON_PACKAGE_MISSING:
        rprint("[red]The Python OCR adapter is missing from this build.[/red]")
        rprint(
            "  [dim]The engine itself is not the problem — reinstall Haydar to "
            "restore the bundled adapter.[/dim]"
        )
    elif info.status is TesseractStatus.NOT_FOUND:
        rprint("[yellow]Not installed:[/yellow] no text recognition engine is active.")
    elif info.status is TesseractStatus.WRONG_VERSION:
        rprint(f"[yellow]Tesseract {version} at {path} is older than v4.[/yellow]")
    else:
        rprint(f"[red]The engine at {path} could not be verified.[/red]")


@ocr_app.command("status")
@_profile_command
def ocr_status_command() -> None:
    """Show text recognition readiness and how many images are waiting."""
    info = detect_tesseract()
    if info.detail:
        logger.warning("OCR readiness check failed: %s", info.detail)

    rprint("[bold]Text recognition:[/bold]")
    _render_ocr_readiness(info)

    from haydar.ocr import read_active_pointer

    pointer = read_active_pointer()
    if pointer:
        rprint(
            f"  [dim]Private install:[/dim] version {escape(str(pointer.get('version', '?')))}"
        )

    deferred = _deferred_image_count()
    if deferred:
        rprint(f"\n[yellow]{deferred} image(s) are waiting for text recognition.[/yellow]")

    if info.status is TesseractStatus.FOUND:
        if deferred:
            rprint("[dim]Run `haydar-cli.exe ocr backfill` to index them now.[/dim]")
    elif info.status is TesseractStatus.PYTHON_PACKAGE_MISSING:
        # Distinct from a missing engine, and the one state `ocr install` cannot
        # resolve: the adapter is checked before the binary is ever looked for,
        # so installing an engine changes nothing until the build is repaired.
        pass
    else:
        console.print(get_install_instructions(), markup=False)


@ocr_app.command("install")
@_profile_command
def ocr_install_command(
    force: bool = typer.Option(
        False, "--force", help="Reinstall even when an engine is already active."
    ),
    backfill: bool = typer.Option(
        True,
        "--backfill/--no-backfill",
        help="Index images that were waiting for OCR once installation succeeds.",
    ),
) -> None:
    """Download, verify, and privately activate the text recognition engine."""
    from haydar.ocr import OcrProvisionError, install_ocr

    try:
        with console.status("[cyan]Setting up text recognition...") as status:

            def report(event) -> None:
                status.update(f"[cyan]{escape(event.message)}")

            result = install_ocr(progress_callback=report, force=force)
    except OcrProvisionError as exc:
        # Already phrased for a person; the error code is the diagnostic detail.
        logger.warning("OCR provisioning failed (%s)", exc.error_code)
        _fail(exc)
    except Exception as exc:
        _fail(exc)

    if not result.ready:
        _fail(Exception(result.message or "Text recognition setup did not finish."))

    rprint(f"[green]+[/green] {escape(result.message)}")
    if result.executable_path:
        rprint(f"[dim]Engine: {escape(result.executable_path)}[/dim]")

    if backfill:
        _run_ocr_backfill(result.version_token)


@ocr_app.command("backfill")
@_profile_command
def ocr_backfill_command() -> None:
    """Index images that were deferred or read by an older engine."""
    info = detect_tesseract()
    if info.status is not TesseractStatus.FOUND:
        exc = Exception("Text recognition is not available yet.")
        exc.hint = "Install Tesseract 4+ with English data, then run haydar-cli.exe ocr-status."
        _fail(exc)

    version_token = f"tesseract-{info.version}" if info.version else "tesseract"
    _run_ocr_backfill(version_token)


def _deferred_image_count() -> int:
    """How many images are recorded as waiting for OCR."""
    try:
        from haydar.indexer.cache import FileCache

        cache = FileCache()
        try:
            return cache.count_by_disposition().get("ocr_deferred", 0)
        finally:
            cache.close()
    except Exception:
        logger.debug("Could not read cache dispositions", exc_info=True)
        return 0


def _run_ocr_backfill(version_token: str) -> None:
    """Run the image-only backfill over the same coordinator the GUI uses."""
    config = HaydarConfig.load()
    _check_ready(config)

    from haydar.indexer.engine import JobOutcome
    from haydar.indexer.jobs import IndexJobCoordinator

    rprint("\n[bold]Adding image text to search...[/bold]")
    coordinator = IndexJobCoordinator(config)
    try:
        coordinator.start_ocr_backfill(version_token)
        coordinator.wait_for_terminal()
    except KeyboardInterrupt:
        coordinator.cancel()
        coordinator.wait_for_terminal(timeout=30)
        rprint("\n[yellow]Backfill cancelled. Indexed images remain searchable.[/yellow]")
        raise typer.Exit(1) from None
    except Exception as exc:
        _fail(exc)

    snapshot = coordinator.snapshot()
    if snapshot.outcome is JobOutcome.FAILED:
        _fail(Exception(snapshot.error_message or "The image backfill failed."))

    rprint(
        f"[green]+[/green] {snapshot.committed_files} image(s) indexed, "
        f"{snapshot.ocr_deferred} still deferred."
    )


# -- haydar ocr-status ----------------------------------------------------------


@app.command("ocr-status")
def ocr_status() -> None:
    """Show Tesseract OCR installation status and install instructions.

    Retained as an alias for `haydar-cli.exe ocr status`, which is the form the
    other commands point at.
    """
    info = detect_tesseract()
    if info.detail:
        logger.warning("OCR readiness check failed: %s", info.detail)

    version = escape(info.version or "unknown")
    path = escape(info.path or "unknown")
    if info.status is TesseractStatus.FOUND:
        rprint(f"[green]Tesseract {version} found at {path}; image OCR enabled.[/green]")
    elif info.status is TesseractStatus.PYTHON_PACKAGE_MISSING:
        rprint("[red]Haydar's Python OCR adapter is not installed; image OCR disabled.[/red]")
        console.print(get_install_instructions(), markup=False)
    elif info.status is TesseractStatus.NOT_FOUND:
        rprint("[red]Tesseract executable not found; image OCR disabled.[/red]")
        console.print(get_install_instructions(), markup=False)
    elif info.status is TesseractStatus.WRONG_VERSION:
        rprint(f"[yellow]Tesseract {version} found at {path}, but v4+ is required.[/yellow]")
        console.print(get_install_instructions(), markup=False)
    else:
        rprint(f"[red]Tesseract at {path} could not be verified; image OCR disabled.[/red]")
        rprint("[dim]Check the Haydar log, then run `haydar-cli.exe ocr status` again.[/dim]")


# -- haydar update-check --------------------------------------------------------


@app.command("update-check")
@_profile_command
def update_check(
    force: bool = typer.Option(
        False,
        "--force",
        help="Force check even if interval has not elapsed.",
    ),
) -> None:
    """Check for a newer Haydar release on GitHub."""
    import time

    from haydar.updater import get_latest_version, get_release_url, is_newer

    config = HaydarConfig.load()
    now = time.time()

    if not force:
        if not config.update_check_interval_hours:
            rprint("Update checks are disabled. Use --force for a one-time check.")
            return
        if now < config.update_check_snoozed_until:
            rprint("Up to date (update notification dismissed temporarily).")
            return
        elapsed = now - config.last_update_check
        if 0 <= elapsed < config.update_check_interval_hours * 3600:
            rprint("Up to date (last checked recently).")
            return

    latest = get_latest_version()
    if latest is None:
        _fail(Exception("Could not reach GitHub."))

    if is_newer(latest, __version__):
        rprint(f"Update available: {latest}")
        rprint(f"Download: {get_release_url(latest)}")
    else:
        rprint(f"Up to date (current: {__version__}).")

    config.last_update_check = time.time()
    config.save()


# -- haydar uninstall -------------------------------------------------------------


@app.command()
@_profile_command
def uninstall(
    remove_data: bool = typer.Option(
        False,
        "--remove-data",
        help="Back up and delete the current Haydar profile, including settings and index.",
    ),
    profile: Path | None = typer.Option(
        None, "--profile", help="Require the active profile to match this path before removal.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Print what would be removed without removing anything.",
    ),
    yes: bool = typer.Option(
        False,
        "--yes", "-y",
        help="Skip interactive confirmation.",
    )
) -> None:
    """Remove Haydar's autostart entry, and optionally its indexed data.

    Indexed data and configuration in ``~/.haydar`` are **preserved by default**,
    matching ``uninstall.ps1 -RemoveData``: reinstalling or upgrading must never
    silently discard a user's index, and the two uninstallers must not disagree
    about what "uninstall" means. Pass ``--remove-data`` to delete it.
    """
    import shutil
    import uuid

    from haydar.config import get_watcher_startup_path

    if profile is not None and profile.absolute() != HAYDAR_DIR:
        raise ValueError("Requested profile does not match the active Haydar profile.")
    bat_path = get_watcher_startup_path()

    rprint("[bold]Uninstalling Haydar...[/bold]\n")

    if dry_run:
        rprint("[yellow]DRY RUN - No files will be removed.[/yellow]")
        if remove_data:
            state = "" if HAYDAR_DIR.exists() else " (Not found)"
            rprint(f"Would back up and delete: [cyan]{HAYDAR_DIR}[/cyan]{state}")
        else:
            rprint(f"Would keep: [cyan]{HAYDAR_DIR}[/cyan] (use --remove-data to delete)")

        state = "" if bat_path.exists() else " (Not found)"
        rprint(f"Would delete: [cyan]{bat_path}[/cyan]{state}")
        raise typer.Exit(0)

    if remove_data and not yes:
        confirm = typer.confirm(f"Delete Haydar data in {HAYDAR_DIR}? A private ZIP will remain on your Desktop or in your home folder. Continue?", default=False)
        if not confirm:
            raise typer.Exit(0)

    if remove_data and HAYDAR_DIR.exists():
        from haydar.search.maintenance import uninstall_files

        files = uninstall_files(HAYDAR_DIR)
        identifier = uuid.uuid4().hex
        desktop = Path.home() / "Desktop"
        backup_dir = desktop if desktop.is_dir() else Path.home()
        if backup_dir.resolve().is_relative_to(HAYDAR_DIR):
            raise ValueError("Cannot create a backup inside the removal target.")
        backup_path = backup_dir / f"haydar_backup_{identifier}"

        rprint(f"Creating backup of {HAYDAR_DIR}...")
        try:
            shutil.make_archive(str(backup_path), 'zip', str(HAYDAR_DIR))
            rprint(f"[green]+[/green] Backup saved to: {backup_path}.zip")
        except Exception as e:
            rprint(f"[red]x[/red] Failed to create backup: {e}")
            rprint("Aborting uninstall to prevent data loss.")
            raise typer.Exit(1)

        try:
            for handler in logging.getLogger().handlers[:]:
                if isinstance(handler, logging.FileHandler) and Path(handler.baseFilename).is_relative_to(HAYDAR_DIR):
                    logging.getLogger().removeHandler(handler)
                    handler.close()
            for file in files:
                file.unlink()
            # Only prune directories containing recognized data or created by ensure_dirs().
            directories = {p for file in files for p in file.parents if p.is_relative_to(HAYDAR_DIR)}
            directories.update(HAYDAR_DIR / name for name in (
                "db", "logs", "models", "cache", "bin", "ocr", "ocr/versions", "ocr/staging",
            ))
            for folder in sorted(directories, reverse=True):
                if folder.is_dir() and not any(folder.iterdir()):
                    folder.rmdir()
            rprint(f"[green]+[/green] Removed Haydar data from {escape(str(HAYDAR_DIR))}")
        except Exception as e:
            _fail(e)
    elif not remove_data:
        rprint(f"[green]+[/green] Kept your index and settings in {HAYDAR_DIR}")

    # Delete autostart
    if bat_path.exists():
        try:
            bat_path.unlink()
            rprint(f"[green]+[/green] Removed autostart script {bat_path}")
        except Exception as e:
            rprint(f"[red]x[/red] Failed to remove autostart script: {e}")

    rprint("\n[green bold]+ Haydar uninstalled successfully.[/green bold]")


# -- haydar version -------------------------------------------------------------


def _version_callback(value: bool) -> None:
    if value:
        rprint(f"Haydar v{__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False,
        "--version", "-v",
        help="Show version and exit.",
        callback=_version_callback,
        is_eager=True,
    ),
) -> None:
    """Haydar -- Find any file by what it contains, not what it's named."""
    from haydar.logging_setup import setup_logging

    setup_logging()

# -- Helpers --------------------------------------------------------------------


def _print_init_ocr_status(info: TesseractInfo) -> None:
    """Render a concise, markup-safe OCR readiness notice during initialization."""
    if info.detail:
        logger.warning("OCR readiness check failed: %s", info.detail)

    version = escape(info.version or "unknown")
    if info.status is TesseractStatus.FOUND:
        rprint(f"[green]✓ Tesseract {version} found — image OCR enabled.[/green]")
    elif info.status is TesseractStatus.PYTHON_PACKAGE_MISSING:
        # Never a pip instruction: the adapter ships inside the application, so
        # its absence is a build problem the user cannot fix with a package
        # manager.
        rprint("[yellow]This build's OCR adapter is missing. Image OCR disabled.[/yellow]")
        rprint("[dim]Reinstall Haydar to restore image text search.[/dim]")
    elif info.status is TesseractStatus.NOT_FOUND:
        rprint("[yellow]Tesseract executable not found. Image OCR disabled.[/yellow]")
        rprint("[dim]Install Tesseract 4+ with English data, then run haydar-cli.exe ocr-status.[/dim]")
    elif info.status is TesseractStatus.WRONG_VERSION:
        rprint(f"[yellow]⚠ Tesseract {version} found but v4+ required. Image OCR disabled.[/yellow]")
        rprint("[dim]Install Tesseract 4+ with English data, then run haydar-cli.exe ocr-status.[/dim]")
    else:
        rprint("[yellow]Tesseract could not be verified. Image OCR disabled; check the Haydar log.[/yellow]")


def launch_ui() -> None:
    """Entry point for the `haydar-ui` gui-script (windowed, no console)."""
    from haydar.gui_main import main

    main()


def _fail(exc: Exception) -> None:
    """Print a friendly error (with hint if present) and raise typer.Exit(1).

    Re-raises typer.Exit unchanged so a deliberate clean exit (e.g. exit code 0
    for 'no results') inside a try/except is not turned into a failure.
    """
    from haydar.config import get_log_path

    if isinstance(exc, typer.Exit):
        raise exc

    rprint(f"[red]x {escape(str(exc))}[/red]")
    hint = getattr(exc, "hint", None)
    if hint:
        rprint(f"[dim]{escape(str(hint))}[/dim]")

    log_msg = f"Full log: {get_log_path()}"
    normalized_path = os.path.normcase(str(get_log_path())).replace("\\", "/")
    rendered = f"{exc}\n{hint or ''}".replace("\\", "/").lower()
    if normalized_path.lower() not in rendered:
        rprint(f"[dim]{escape(log_msg)}[/dim]")

    raise typer.Exit(1)


def _warning(message: str) -> None:
    """Render a safe nonfatal warning with the canonical diagnostic path."""
    from haydar.config import get_log_path

    rprint(f"[yellow]! {escape(message)}[/yellow]")
    rprint(f"[dim]{escape(f'Full log: {get_log_path()}')}[/dim]")


def _check_ready(config: HaydarConfig) -> None:
    """Abort if search prerequisites are unavailable, or the schema is outdated.

    Gating is on ``search_ready``, not on the legacy ``initialized`` flag and not
    on crawl completion: a partial index is a valid, searchable state.
    """
    if not config.search_ready:
        exc = Exception("Haydar's search components are not ready yet.")
        exc.hint = (
            "Launch haydar.exe to finish setup, or run `haydar-cli.exe init` for "
            "an interactive setup."
        )
        _fail(exc)

    from haydar.config import CURRENT_SCHEMA_VERSION
    if config.schema_version > CURRENT_SCHEMA_VERSION:
        exc = Exception(
            f"The index schema v{config.schema_version} is newer than this Haydar version supports."
        )
        exc.hint = "Install the newer Haydar version that created this index; do not reindex with this version."
        _fail(exc)
    if config.schema_version < CURRENT_SCHEMA_VERSION:
        exc = Exception(
            f"Database schema update required (v{config.schema_version} to v{CURRENT_SCHEMA_VERSION})."
        )
        exc.hint = "Run `haydar-cli.exe reindex` to update the database; your files are unaffected."
        _fail(exc)


# Retained under its historical name for callers and tests that predate the
# explicit lifecycle fields.
_check_initialized = _check_ready


def _print_index_stats(stats: dict) -> None:
    """Pretty-print indexing statistics."""
    table = Table(title="Index Statistics", show_header=True, header_style="bold cyan")
    table.add_column("Metric", style="bold")
    table.add_column("Value", justify="right", style="green")

    table.add_row("Files indexed", str(stats.get("files_indexed", 0)))
    table.add_row("Chunks stored", str(stats.get("chunks_stored", 0)))
    table.add_row("Files skipped (size)", str(stats.get("files_skipped_size", 0)))
    table.add_row("Files skipped (error)", str(stats.get("files_skipped_error", 0)))
    table.add_row("Total text extracted", _human_size(stats.get("total_text_bytes", 0)))

    if stats.get("db_size_bytes"):
        table.add_row("Database size", _human_size(stats["db_size_bytes"]))

    console.print(table)


def _human_size(size_bytes: int) -> str:
    """Convert bytes to human-readable string."""
    for unit in ("B", "KB", "MB", "GB"):
        if abs(size_bytes) < 1024:
            return f"{size_bytes:.1f} {unit}"
        size_bytes /= 1024  # type: ignore[assignment]
    return f"{size_bytes:.1f} TB"
