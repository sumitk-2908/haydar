"""Explicit local deletion scopes. Never recursively remove a profile tree."""

import json
import os
import re
from copy import copy
from pathlib import Path

from haydar import config as cfg
from haydar.ownership import profile_writer

_DATABASE = re.compile(
    r"(?:chroma\.sqlite3|haydar_cache\.db)(?:-wal|-shm|-journal)?|"
    r"(?:haydar_cache|active)\.corrupt-[0-9a-f]{32}|"
    r"active\.json|initial-policy\.json|pending\.json|verified-scope|haydar-generation\.json|"
    r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/"
    r"(?:header\.bin|data_level0\.bin|length\.bin|link_lists\.bin|index_metadata\.pickle)"
)


def _derived(relative: str) -> bool:
    if relative.startswith("cache/"):
        return bool(re.fullmatch(r"cache/(?:[a-f0-9]{32}|[a-f0-9]{64})\.txt", relative))
    if not relative.startswith("db/"):
        return False
    name = re.sub(r"^generations/[0-9a-f]{32}/", "", relative[3:])
    return bool(_DATABASE.fullmatch(name))


def _check_root(root: Path) -> None:
    override = os.environ.get(cfg.HOME_ENV_VAR, "").strip()
    if override:
        raw = Path(override).expanduser().absolute()
        if raw.resolve() == root and cfg.redirected(raw):
            raise ValueError("Refusing removal through a redirected profile path.")
    if (not root.is_absolute() or root.parent == root or root == Path.home()
            or root in Path.home().parents or cfg.redirected(root)):
        raise ValueError("Unsafe Haydar profile path. No files removed.")


def _walk(root: Path):
    for item in root.iterdir():
        if cfg.redirected(item):
            raise ValueError("A profile link or junction needs manual review. No files removed.")
        if item.is_dir():
            yield from _walk(item)
        else:
            yield item


def clear_index(config: cfg.HaydarConfig) -> None:
    """Caller has drained all workers and closed the search clients."""
    with profile_writer("Haydar clear index", shared=True):
        root = cfg.HAYDAR_DIR
        _check_root(root)
        config.check_revision()
        if config.schema_version > cfg.CURRENT_SCHEMA_VERSION:
            raise ValueError("Newer index format.")
        files = []
        for directory in (root / "db", root / "cache"):
            if cfg.redirected(directory):
                raise ValueError("Unsafe data directory.")
            if directory.is_dir():
                files.extend(p for p in _walk(directory) if _derived(p.relative_to(root).as_posix()))
        draft = copy(config)
        draft.search_ready = False
        draft.initial_index_state = "not_started"
        draft.initial_index_pause_reason = draft.initial_index_error = ""
        draft.save()
        config.__dict__.update(vars(draft))
        for file in files:
            file.unlink()


def uninstall_files(root: Path) -> list[Path]:
    """Reject mixed-use folders before archiving or removing any data."""
    _check_root(root)
    config = root / "config.json"
    if not config.is_file() or cfg.redirected(config):
        raise ValueError("No Haydar profile found. No files removed.")
    raw = json.loads(config.read_text(encoding="utf8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("folders"), list) or "search_ready" not in raw:
        raise ValueError("Unrecognized Haydar profile. No files removed.")
    if cfg.HaydarConfig.from_raw(raw).schema_version > cfg.CURRENT_SCHEMA_VERSION:
        raise ValueError("Newer index format. No files removed.")
    files = list(_walk(root))
    for path in files:
        relative = path.relative_to(root).as_posix()
        if _derived(relative) or relative in {"config.json", ".indexing.lock", "bin/rg.exe", "bin/rg"}:
            continue
        if re.fullmatch(r"logs/haydar\.log(?:\.[1-3])?|bin/\.cache/ripgrep-[\w.-]+\.(zip|tar\.gz)", relative):
            continue
        if re.fullmatch(r"models/(?:\.locks/)?models--[\w.-]+/(?:refs/main|"
                        r"blobs/[a-f0-9]{40,64}|[a-f0-9]{40,64}\.lock|"
                        r"snapshots/[a-f0-9]{40}/(?:1_Pooling/)?(?:config\.json|config_sentence_transformers\.json|"
                        r"modules\.json|model\.safetensors|vocab\.txt|tokenizer(?:_config)?\.json|"
                        r"special_tokens_map\.json|sentence_bert_config\.json|README\.md|\.gitattributes|data_config\.json))",
                        relative):
            continue
        raise ValueError("Unrecognized files in this profile. Review the data directory before removal.")
    return files
