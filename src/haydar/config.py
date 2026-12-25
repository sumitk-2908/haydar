"""
Haydar configuration management.

Config is stored as JSON at ~/.haydar/config.json.
Database (ChromaDB) lives at ~/.haydar/db/.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
from collections.abc import Mapping
from copy import copy
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
_CONFIG_WRITE_LOCK = threading.RLock()

# ── Paths ──────────────────────────────────────────────────────────────────────

# Every Haydar path below derives from one root, so overriding the root is the
# only supported way to run against an isolated profile. The packaged startup
# probe depends on this: it launches the real ``haydar.exe`` against a throwaway
# profile and must not be able to reach the user's data. Like every constant in
# this module the root is bound at import time, so the variable has to be set
# before ``haydar.config`` is imported — in-process tests monkeypatch the bound
# copies instead (see ``tests/conftest.py``).
HOME_ENV_VAR = "HAYDAR_HOME"

# Set to a report path by the packaged startup probe. Read here so every layer
# agrees on the name; the windowed entry point also consults it to keep a modal
# error dialog from hanging an unattended run.
STARTUP_PROBE_ENV_VAR = "HAYDAR_STARTUP_PROBE"


def _resolve_haydar_dir() -> Path:
    """Return the Haydar data root, honouring :data:`HOME_ENV_VAR`."""
    override = os.environ.get(HOME_ENV_VAR, "").strip()
    if not override:
        return Path.home() / ".haydar"
    return Path(override).expanduser().resolve()


HAYDAR_DIR = _resolve_haydar_dir()
CONFIG_PATH = HAYDAR_DIR / "config.json"
DB_DIR = HAYDAR_DIR / "db"
LOG_DIR = HAYDAR_DIR / "logs"
MODELS_DIR = HAYDAR_DIR / "models"
CACHE_DIR = HAYDAR_DIR / "cache"
RIPGREP_DIR = HAYDAR_DIR / "bin"
INDEX_LOCK = HAYDAR_DIR / ".indexing.lock"

# Privately provisioned OCR engine. Versions are installed side by side and
# activated by atomically replacing ``current.json``, so a failed or cancelled
# install always leaves the previously working version in place.
OCR_DIR = HAYDAR_DIR / "ocr"
OCR_VERSIONS_DIR = OCR_DIR / "versions"
OCR_STAGING_DIR = OCR_DIR / "staging"
OCR_CURRENT_POINTER = OCR_DIR / "current.json"


def get_log_path() -> Path:
    """Return the path to the main Haydar log file."""
    return LOG_DIR / "haydar.log"


def get_watcher_startup_path() -> Path:
    """Return the per-user Startup script shared by watch and uninstall."""
    return (
        Path.home() / "AppData" / "Roaming" / "Microsoft" / "Windows"
        / "Start Menu" / "Programs" / "Startup" / "haydar_watcher.bat"
    )


# DB Schema Version (increment when changing schema/chunk sizes that require reindex)
CURRENT_SCHEMA_VERSION = 1

# Config file format version, independent of the vector schema version. Bump it
# only when the *shape* of config.json changes in a way that needs migration; a
# chunking or embedding change bumps CURRENT_SCHEMA_VERSION instead.
CONFIG_FORMAT_VERSION = 3

# Terminal states after which the file watcher may safely start. `complete` is
# the normal path; `cancelled`/`failed` mean the crawl stopped but committed
# work is durable and no writer is active.
SAFE_TERMINAL_INDEX_STATES: frozenset[str] = frozenset({
    "cancelled",
    "failed",
    "complete",
})

INITIAL_INDEX_STATES: frozenset[str] = frozenset({
    "not_started",
    "running",
    "paused",
    "cancelled",
    "failed",
    "complete",
})

# Why a run is in `paused`. A user pause must not be silently auto-resumed at
# the next launch, while a process that died mid-crawl should resume itself.
PAUSE_REASONS: frozenset[str] = frozenset({
    "",            # no pause recorded
    "user",        # explicit user request; requires explicit Resume
    "interrupted", # prior process ended while running; auto-resumes
})


def valid_hotkey(value: str) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"(<\w+>|\w+)(\+(<\w+>|\w+))*", value))


class ConfigFormatError(Exception):
    """A config file this build cannot safely read or rewrite.

    Raised for a future ``config_format_version``. Callers must fail closed:
    show an upgrade message and leave both config and index untouched.
    """

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint



def _resolve_known_folder(guid_hex: str, fallback_name: str) -> Path | None:
    """Resolve a Windows known folder via ``SHGetKnownFolderPath`` with fallback."""
    if os.name == "nt":
        try:
            import ctypes
            import ctypes.wintypes

            folder_id = ctypes.create_string_buffer(bytes.fromhex(guid_hex))
            buffer = ctypes.c_wchar_p()
            result = ctypes.windll.shell32.SHGetKnownFolderPath(
                ctypes.byref(folder_id), 0, None, ctypes.byref(buffer)
            )
            try:
                if result == 0 and buffer.value:
                    candidate = Path(buffer.value)
                    if candidate.is_dir():
                        return candidate
            finally:
                ctypes.windll.ole32.CoTaskMemFree(buffer)
        except Exception:
            logger.debug("Could not resolve known folder %s", fallback_name, exc_info=True)

    fallback = Path.home() / fallback_name
    return fallback if fallback.is_dir() else None


def get_documents_folder() -> Path | None:
    """Resolve the user's Documents known folder, or ``None`` if unavailable.

    On Windows the localized known folder is resolved through ``SHGetKnownFolderPath``
    so a non-English install (Documenti, Dokumente, 文档) is found correctly. The
    English ``~/Documents`` name is only a fallback, and a redirected Documents
    folder on another drive is honoured by the known-folder path.
    """
    # FOLDERID_Documents {FDD39AD0-238F-46AF-ADB4-6C85480369C7}
    return _resolve_known_folder("d09ad3fd8f23af46adb46c85480369c7", "Documents")


def get_optional_default_folders() -> list[tuple[str, Path]]:
    """Return optional user folders (Desktop, Downloads) for onboarding opt-in."""
    candidates = [
        # FOLDERID_Desktop {B4BFCC3A-DB2C-424C-B029-7FE99A87C641}
        ("Desktop", "3accbfb42cdb4c42b0297fe99a87c641"),
        # FOLDERID_Downloads {374DE290-123F-4565-9164-39C4925E467B}
        ("Downloads", "90e24d373f126545916439c4925e467b"),
    ]
    resolved: list[tuple[str, Path]] = []
    for label, guid_hex in candidates:
        path = _resolve_known_folder(guid_hex, label)
        if path is not None:
            resolved.append((label, path))
    return resolved


def _default_folders() -> list[str]:
    """Return the safe default folder for a genuinely fresh installation.

    Only Documents is selected automatically. Potentially very large locations
    such as Desktop, Downloads, whole drives, and network shares require an
    explicit bounded pre-scan and user confirmation in the first-run UI.

    This is called *only* when no ``folders`` key was persisted. An existing
    configuration always keeps its own list, including an intentionally empty one.
    """
    documents = get_documents_folder()
    return [str(documents)] if documents is not None else []


# ── File type size limits (bytes) ──────────────────────────────────────────────

DEFAULT_SIZE_LIMITS: dict[str, int] = {
    # Plain text / code: 10 MB
    "text": 10 * 1024 * 1024,
    # PDF / DOCX: 100 MB
    "document": 100 * 1024 * 1024,
    # Images (OCR): 20 MB
    "image": 20 * 1024 * 1024,
}

# ── Supported extensions ───────────────────────────────────────────────────────

TEXT_EXTENSIONS: set[str] = {
    ".txt", ".md", ".csv", ".log", ".rst", ".ini", ".cfg", ".conf",
    ".env", ".toml", ".yaml", ".yml",
}

CODE_EXTENSIONS: set[str] = {
    ".py", ".js", ".ts", ".jsx", ".tsx", ".java", ".c", ".cpp", ".h",
    ".hpp", ".cs", ".rs", ".go", ".rb", ".php", ".swift", ".kt",
    ".scala", ".r", ".m", ".sql", ".sh", ".bash", ".ps1", ".bat",
    ".html", ".css", ".scss", ".less", ".json", ".xml", ".svg",
    ".vue", ".svelte", ".dart", ".lua", ".pl", ".ex", ".exs",
    ".zig", ".nim", ".v", ".gradle", ".cmake", ".makefile",
}

DOCUMENT_EXTENSIONS: set[str] = {
    ".pdf", ".docx",
}

IMAGE_EXTENSIONS: set[str] = {
    ".png", ".jpg", ".jpeg", ".tiff",
}

ALL_INDEXABLE_EXTENSIONS: set[str] = (
    TEXT_EXTENSIONS | CODE_EXTENSIONS | DOCUMENT_EXTENSIONS | IMAGE_EXTENSIONS
)

# ── Excluded patterns ─────────────────────────────────────────────────────────

ROOT_ANCHORED_EXCLUSIONS: set[str] = {
    "windows",
    "program files",
    "program files (x86)",
    "programdata",
    "$recycle.bin",
    "system volume information",
    "recovery",
    "perflogs",
}

DEFAULT_EXCLUDED_PATTERNS: list[str] = [
    "node_modules",
    ".git",
    ".svn",
    "__pycache__",
    ".venv",
    "venv",
    ".env",
    "dist",
    "build",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    "*.egg-info",
    ".haydar",
    ".svelte-kit",
    "target",
    "out",
    ".next",
    "vendor",
    ".idea",
    ".vscode",
    "appdata",
    "temp",
    "tmp",
    "hiberfil.sys",
    "pagefile.sys",
    "swapfile.sys",
    ".cache",
    ".ruff_cache",
    "coverage",
    "htmlcov",
    ".npm",
    ".DS_Store",
    "Thumbs.db",
]


# ── Config dataclass ──────────────────────────────────────────────────────────

@dataclass
class HaydarConfig:
    """Main configuration for Haydar."""

    # Folders to index. Fresh installs select Documents only; existing JSON
    # configurations retain their explicitly persisted folder list.
    folders: list[str] = field(default_factory=_default_folders)

    # Patterns to exclude (directory/file name fragments)
    excluded_patterns: list[str] = field(
        default_factory=lambda: list(DEFAULT_EXCLUDED_PATTERNS)
    )

    # File size limits per type (bytes)
    size_limits: dict[str, int] = field(
        default_factory=lambda: dict(DEFAULT_SIZE_LIMITS)
    )

    # Embedding model
    embedding_model: str = "all-MiniLM-L6-v2"

    # Chunk settings
    chunk_size: int = 224  # content tokens
    chunk_overlap: int = 34

    # Batching settings for embedding
    embedding_batch_size: int = 256

    # Hotkey
    hotkey: str = "<ctrl>+<space>"  # pynput format

    # Watcher
    watcher_debounce_seconds: float = 0.5

    # UI search typing debounce (decoupled from filesystem watcher debounce)
    search_debounce_ms: int = 180

    results_limit: int = 10
    default_search_mode: str = "semantic"  # "semantic" | "keyword"
    window_opacity: int = 92        # percent, 50–100
    always_on_top: bool = True
    last_update_check: float = 0.0
    update_check_interval_hours: float = 24.0
    update_check_snoozed_until: float = 0.0

    # First launch what's new
    last_seen_version: str = ""

    # Config file format version, independent of ``schema_version``.
    config_format_version: int = CONFIG_FORMAT_VERSION
    settings_revision: int = 0

    # Setup lifecycle. These are the only inputs to GUI launch decisions.
    folders_configured: bool = False
    search_ready: bool = False
    initial_index_state: str = "not_started"
    initial_index_error: str = ""
    initial_index_pause_reason: str = ""

    # Legacy compatibility mirror, kept serialized for one release window so an
    # older build can still read this file. Writers derive it from
    # ``search_ready`` in :meth:`save`; never assign it independently and never
    # read it to make a decision.
    initialized: bool = False

    # DB Schema Version
    schema_version: int = CURRENT_SCHEMA_VERSION

    # Keys present in config.json that this build does not know about. Retained
    # verbatim so a downgrade/upgrade cycle cannot erase a newer build's fields.
    unknown_keys: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def refresh_scope(self) -> bool:
        with _CONFIG_WRITE_LOCK:
            return self._refresh_scope()

    def _refresh_scope(self) -> bool:
        """Notice CLI edits in a running desktop session without loading a new model."""
        previous = getattr(self, "_scope_revision", None)
        if previous is None:
            return False
        try:
            revision = CONFIG_PATH.stat().st_mtime_ns
            if revision == previous:
                return False
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            current = HaydarConfig.from_raw(raw)
            folders = current.roots()
            patterns = current.excluded_patterns
            self._scope_revision = revision
        except (OSError, ValueError, TypeError, AttributeError, ConfigFormatError):
            # Never substitute Documents if the previously loaded file disappears.
            folders, patterns = [], self.excluded_patterns
        if folders == self.folders and patterns == self.excluded_patterns:
            return False
        self.folders, self.excluded_patterns = folders, patterns
        return True

    def roots(self) -> list[str]:
        return collapse_roots(self.folders)

    def allows(self, path: Path, *, available: bool = True) -> bool:
        if not path.is_absolute() or is_excluded(path, self.excluded_patterns):
            return False
        if not any(contains(root, path) for root in self.roots()):
            return False
        if not available:
            return True
        try:
            return path.is_file() and not redirected(path)
        except (OSError, RuntimeError):
            return False

    def __post_init__(self) -> None:
        if self.initial_index_state not in INITIAL_INDEX_STATES:
            logger.warning(
                "Unknown initial index state %r; treating it as not_started",
                self.initial_index_state,
            )
            self.initial_index_state = "not_started"
        if self.initial_index_pause_reason not in PAUSE_REASONS:
            self.initial_index_pause_reason = ""
        if self.default_search_mode not in ("semantic", "keyword"):
            self.default_search_mode = "semantic"
        # A persisted ``running`` value is deliberately preserved here. Recovery
        # to ``paused`` is an auditable transition performed by
        # ``haydar.lifecycle.IndexLifecycle.recover_interrupted_run()``, not a
        # silent side effect of constructing a dataclass, so callers and tests
        # can observe that it happened.

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON payload for this config, including unknown keys."""
        known = {
            f.name: getattr(self, f.name)
            for f in fields(self)
            if f.name != "unknown_keys"
        }
        # Known fields win: an unknown key can never shadow a field this build
        # actively manages.
        return {**self.unknown_keys, **known}

    def validate(self) -> None:
        """Common bounds for persisted JSON, CLI edits and desktop drafts."""
        for name, low, high in (
            ("chunk_size", 1, 2000), ("chunk_overlap", 0, 200),
            ("embedding_batch_size", 1, 4096), ("results_limit", 1, 50),
            ("search_debounce_ms", 0, 10000), ("window_opacity", 50, 100),
            ("settings_revision", 0, 2**63 - 1), ("schema_version", 0, 2**31 - 1),
            ("config_format_version", 1, CONFIG_FORMAT_VERSION),
        ):
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise ConfigFormatError(f"{name} must be an integer between {low} and {high}.")
        if self.default_search_mode not in ("semantic", "keyword"):
            raise ConfigFormatError("default_search_mode must be semantic or keyword.")
        if self.chunk_overlap >= self.chunk_size:
            raise ConfigFormatError("chunk_overlap must be smaller than chunk_size.")
        for name, minimum, maximum in (
            ("watcher_debounce_seconds", 0.05, 60.0),
            ("update_check_interval_hours", 0, 8760),
            ("last_update_check", 0, 253402300799),
            ("update_check_snoozed_until", 0, 253402300799),
        ):
            value = getattr(self, name)
            if type(value) not in (float, int) or not minimum <= value <= maximum:
                raise ConfigFormatError(f"{name} must be between {minimum} and {maximum}.")
        if (not isinstance(self.size_limits, dict)
                or not DEFAULT_SIZE_LIMITS.keys() <= self.size_limits.keys()
                or any(type(n) is not int or not 1 <= n <= 2**30 for n in self.size_limits.values())):
            raise ConfigFormatError("size_limits must include text, document and image (1 byte to 1 GiB).")
        for name in ("folders", "excluded_patterns"):
            items = getattr(self, name)
            if not isinstance(items, list) or any(
                not isinstance(item, str) or not item.strip() or "\0" in item for item in items
            ):
                raise ConfigFormatError(f"{name} must be a list of nonempty strings.")
        for name in ("always_on_top", "folders_configured", "search_ready", "initialized"):
            if type(getattr(self, name)) is not bool:
                raise ConfigFormatError(f"{name} must be a boolean.")
        if not valid_hotkey(self.hotkey):
            raise ConfigFormatError("Invalid hotkey. Try <ctrl>+<space>.")
        if not isinstance(self.embedding_model, str) or not self.embedding_model.strip():
            raise ConfigFormatError("embedding_model cannot be empty.")

    def check_revision(self) -> None:
        with _CONFIG_WRITE_LOCK:
            if hasattr(self, "_saved_settings"):
                current = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                if not isinstance(current, dict):
                    raise ConfigFormatError("Expected a configuration object.")
                if migrate_raw_config(current).get("settings_revision", 0) != self._saved_settings.base:
                    raise ConfigFormatError("These settings are out of date. Reopen Settings.")

    def publish(self, revision: SettingsRevision) -> None:
        """Merge only editable fields into the latest lifecycle under the save lock."""
        with _CONFIG_WRITE_LOCK:
            draft = revision.apply_to(self)
            draft.settings_revision += 1
            draft.save()
            self.__dict__.update(vars(draft))

    def save(self) -> None:
        from haydar.ownership import profile_writer

        with _CONFIG_WRITE_LOCK, profile_writer("Haydar settings", shared=True):
            self.check_revision()
            previous = getattr(self, "_saved_settings", None)
            settings = SettingsRevision.capture(self)
            if previous is not None and previous != settings and previous.base == settings.base:
                self.settings_revision += 1
            try:
                self._write()
            except Exception:
                self.settings_revision = settings.base
                raise
            self._saved_settings = replace(settings, base=self.settings_revision)

    def _write(self) -> None:
        """Persist config atomically, serializing writers within this process."""
        self.folders = self.roots()
        # ``initialized`` is a derived mirror, never an independent input.
        self.initialized = self.search_ready
        payload = json.dumps(self.to_dict(), indent=2, ensure_ascii=False)
        HAYDAR_DIR.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=CONFIG_PATH.parent,
                prefix=f".{CONFIG_PATH.name}.",
                suffix=".tmp",
                delete=False,
            ) as temp_file:
                temp_path = Path(temp_file.name)
                temp_file.write(payload)
                temp_file.flush()
                os.fsync(temp_file.fileno())
            stamp = temp_path.stat().st_mtime_ns
            os.replace(temp_path, CONFIG_PATH)
            self._scope_revision = stamp
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
        logger.debug("Config saved to %s", CONFIG_PATH)

    @classmethod
    def load(cls) -> HaydarConfig:
        """Load config, migrating older formats without losing user intent.

        Raises :class:`ConfigFormatError` for a config written by a newer build:
        rewriting it would silently drop fields this version does not know how to
        maintain. Corrupt JSON falls back to defaults, because an unreadable file
        carries no intent to preserve.
        """
        try:
            revision = CONFIG_PATH.stat().st_mtime_ns
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise TypeError("configuration root must be an object")
        except FileNotFoundError:
            return cls()
        except OSError as exc:
            raise ConfigFormatError(f"Cannot read {CONFIG_PATH}: {exc}") from exc
        except (json.JSONDecodeError, TypeError, UnicodeDecodeError) as exc:
            logger.warning("Corrupt config file, using defaults: %s", exc)
            from haydar.ownership import profile_writer

            with profile_writer("Haydar config recovery", shared=True):
                if CONFIG_PATH.stat().st_mtime_ns != revision:
                    raise ConfigFormatError("Configuration changed during recovery.") from exc
                _quarantine_corrupt_config()
            return cls()

        config = cls.from_raw(raw)
        config.folders = config.roots()
        config._saved_settings = SettingsRevision.capture(config)
        config._scope_revision = revision
        return config

    @classmethod
    def from_raw(cls, raw: Mapping[str, Any]) -> HaydarConfig:
        """Build a config from parsed JSON, applying the pure migration rules."""
        migrated = migrate_raw_config(raw)
        known_names = {f.name for f in fields(cls) if f.name != "unknown_keys"}
        known = {k: v for k, v in migrated.items() if k in known_names}
        unknown = {k: v for k, v in migrated.items() if k not in known_names}
        for name in ("initial_index_state", "initial_index_pause_reason", "initial_index_error",
                     "last_seen_version", "default_search_mode"):
            if name in known and not isinstance(known[name], str):
                raise ConfigFormatError(f"{name} must be a string.")
        if known.get("default_search_mode", "semantic") not in ("semantic", "keyword"):
            raise ConfigFormatError("default_search_mode must be semantic or keyword.")
        config = cls(**known, unknown_keys=unknown)
        config.validate()
        return config

    def ensure_dirs(self) -> None:
        """Create all required directories."""
        HAYDAR_DIR.mkdir(parents=True, exist_ok=True)
        DB_DIR.mkdir(parents=True, exist_ok=True)
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        MODELS_DIR.mkdir(parents=True, exist_ok=True)
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        RIPGREP_DIR.mkdir(parents=True, exist_ok=True)
        OCR_DIR.mkdir(parents=True, exist_ok=True)
        OCR_VERSIONS_DIR.mkdir(parents=True, exist_ok=True)
        OCR_STAGING_DIR.mkdir(parents=True, exist_ok=True)


@dataclass(frozen=True)
class SettingsRevision:
    """Detached values from the settings form. Never copy lifecycle state back."""

    base: int
    folders: tuple[str, ...]
    excluded_patterns: tuple[str, ...]
    default_search_mode: str
    hotkey: str
    watcher_debounce_seconds: float
    results_limit: int
    window_opacity: int
    always_on_top: bool
    embedding_model: str
    chunk_size: int
    chunk_overlap: int
    update_check_interval_hours: float

    @classmethod
    def capture(cls, config: HaydarConfig) -> SettingsRevision:
        config.validate()
        return cls(
            config.settings_revision, tuple(config.roots()), tuple(config.excluded_patterns),
            config.default_search_mode, config.hotkey, config.watcher_debounce_seconds,
            config.results_limit, config.window_opacity, config.always_on_top,
            config.embedding_model, config.chunk_size, config.chunk_overlap,
            config.update_check_interval_hours,
        )

    def apply_to(self, current: HaydarConfig) -> HaydarConfig:
        if self.base != current.settings_revision:
            raise ConfigFormatError("These settings are out of date. Reopen Settings.")
        draft = copy(current)
        for name, value in vars(self).items():
            if name != "base":
                setattr(draft, name, list(value) if isinstance(value, tuple) else value)
        if draft.folders != current.folders or draft.excluded_patterns != current.excluded_patterns:
            draft.folders_configured = True
            draft.initial_index_state = "not_started"
            draft.initial_index_error = draft.initial_index_pause_reason = ""
        draft.validate()
        return draft


_LIFECYCLE_KEYS = ("folders_configured", "search_ready", "initial_index_state")


def _quarantine_corrupt_config() -> None:
    """Keep a copy of an unreadable config next to it before defaults replace it.

    Falling back to defaults discards whatever the user had configured. The file
    cannot be parsed, so it cannot be migrated, but it can still be preserved for
    manual recovery instead of being overwritten by the next save.
    """
    try:
        if not CONFIG_PATH.exists():
            return
        backup = CONFIG_PATH.with_name(f"{CONFIG_PATH.name}.corrupt-{int(time.time())}")
        os.replace(CONFIG_PATH, backup)
        logger.warning("Unreadable config preserved at %s", backup)
    except OSError as exc:
        raise ConfigFormatError(f"Cannot preserve corrupt config: {exc}") from exc


def migrate_raw_config(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Migrate a parsed config payload to the current format.

    Pure, idempotent, and driven by raw *key presence* rather than by values, so
    a legacy file and an already-migrated file both converge without ever
    inventing intent the user did not express.

    The rules, in order of precedence:

    * A future ``config_format_version`` fails closed.
    * A persisted ``folders`` key always wins, including an empty list. Defaults
      are only ever applied when the key is absent entirely.
    * Explicit lifecycle keys are preserved exactly; missing ones are filled
      conservatively.
    * Legacy ``initialized=true`` with no lifecycle keys means a previously
      working install: ready and complete.
    * ``complete`` is never inferred from ``initialized`` when the caller has
      already written any explicit lifecycle key.
    """
    data = dict(raw)

    format_version = data.get("config_format_version", 1)
    if not isinstance(format_version, int) or isinstance(format_version, bool):
        raise ConfigFormatError("Invalid config_format_version.")
    if format_version > CONFIG_FORMAT_VERSION:
        raise ConfigFormatError(
            f"This configuration was written by a newer Haydar "
            f"(config format v{format_version}; this build supports "
            f"v{CONFIG_FORMAT_VERSION}).",
            hint=(
                "Install the newer Haydar version that created it. Your files, "
                "configuration, and index are unchanged."
            ),
        )
    if format_version < 3 and (data.get("chunk_size"), data.get("chunk_overlap")) == (500, 50):
        # Only migrate the old factory preset. Published generations keep their manifest settings.
        data.update(chunk_size=224, chunk_overlap=34)
    data["config_format_version"] = CONFIG_FORMAT_VERSION

    # Existing data wins: only a genuinely absent key gets defaults.
    if "folders" not in data:
        data["folders"] = _default_folders()


    has_any_lifecycle_key = any(key in data for key in _LIFECYCLE_KEYS)
    legacy_initialized = data.get("initialized") is True

    if not has_any_lifecycle_key:
        if legacy_initialized:
            # A working legacy install: its folders were configured, its model and
            # collection were provisioned, and its crawl had finished.
            data["folders_configured"] = True
            data["search_ready"] = True
            data["initial_index_state"] = "complete"
        else:
            data["folders_configured"] = bool(data["folders"])
            data["search_ready"] = False
            data["initial_index_state"] = "not_started"
    else:
        # Partially written lifecycle state: fill only what is missing, and never
        # infer completion from the legacy flag.
        data.setdefault("folders_configured", bool(data["folders"]))
        data.setdefault("search_ready", False)
        data.setdefault("initial_index_state", "not_started")

    data.setdefault("initial_index_error", "")
    data.setdefault("initial_index_pause_reason", "")
    return data



def get_size_category(extension: str) -> str:
    """Map a file extension to its size-limit category."""
    if extension in DOCUMENT_EXTENSIONS:
        return "document"
    if extension in IMAGE_EXTENSIONS:
        return "image"
    return "text"


def identity(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(path))


def contains(root: str | Path, path: str | Path) -> bool:
    return Path(identity(path)).is_relative_to(identity(root))


def redirected(path: Path) -> bool:
    """Do not follow directory aliases or links outside the selected tree."""
    try:
        return identity(path.resolve()) != identity(path) or path.is_symlink()
    except (OSError, RuntimeError):
        return True


def collapse_roots(folders: list[str]) -> list[str]:
    roots: list[str] = []
    for folder in folders:
        if not isinstance(folder, str) or not Path(folder).is_absolute() or contains(HAYDAR_DIR, folder):
            continue
        if any(contains(root, folder) for root in roots):
            continue
        roots = [root for root in roots if not contains(folder, root)]
        roots.append(os.path.abspath(folder))
    return roots


def validate_folder(value: str) -> str:
    path = Path(value).expanduser().absolute()
    if not value.strip() or not path.is_dir() or redirected(path) or contains(HAYDAR_DIR, path):
        raise ValueError(f"'{value}' is not a valid directory. Choose a folder outside the Haydar profile without links.")
    return os.path.abspath(path)


def is_excluded(path: Path, excluded_patterns: list[str]) -> bool:
    """Check if a path should be excluded from indexing."""
    if contains(HAYDAR_DIR, path):
        return True
    parts = path.parts

    # Check root-anchored exclusions (parts[1] is the folder immediately inside the drive root)
    if len(parts) > 1 and parts[1].lower() in ROOT_ANCHORED_EXCLUSIONS:
        return True

    # Check name-based exclusions
    for pattern in excluded_patterns:
        for part in parts:
            if pattern.startswith("*"):
                # Glob-style suffix match (e.g., *.egg-info)
                if part.lower().endswith(pattern[1:].lower()):
                    return True
            else:
                # Exact match
                if part.lower() == pattern.lower():
                    return True
    return False

class HaydarConfigError(Exception):
    """Exception raised for configuration or missing binary errors."""

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint

def get_rg_path() -> Path:
    """
    Locate the ripgrep binary.
    Checks (1) the PyInstaller bundle, (2) the user data dir (~/.haydar/bin,
    where `haydar init` fetches it for pip installs), then (3) the local dev
    path next to this file. Raises HaydarConfigError if not found.
    """
    import platform
    import sys

    executable_name = "rg.exe" if platform.system().lower() == "windows" else "rg"

    # 1. PyInstaller bundled path
    if hasattr(sys, '_MEIPASS'):
        bundle_path = Path(sys._MEIPASS) / "haydar" / "bin" / executable_name
        if bundle_path.exists():
            return bundle_path

    # 2. User data dir (populated by `haydar init` on pip installs)
    user_path = RIPGREP_DIR / executable_name
    if user_path.exists():
        return user_path

    # 3. Local development path (assuming this file is at src/haydar/config.py)
    dev_path = Path(__file__).resolve().parent / "bin" / executable_name
    if dev_path.exists():
        return dev_path

    raise HaydarConfigError(
        f"The ripgrep binary '{executable_name}' could not be found.",
        hint="Run `haydar-cli.exe init` to download it."
    )
