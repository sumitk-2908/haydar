from __future__ import annotations

import json
import logging
import re
import urllib.request

from packaging.version import InvalidVersion, Version

from haydar import __version__

RELEASES_API = "https://api.github.com/repos/sumitk-2908/haydar/releases/latest"
RELEASES_BASE = "https://github.com/sumitk-2908/haydar/releases/tag"
_MAX_RESPONSE_BYTES = 1024 * 1024

logger = logging.getLogger(__name__)


def get_latest_version(timeout: float = 5.0) -> str | None:
    """Return the original stable release tag, or None on error."""
    try:
        request = urllib.request.Request(
            RELEASES_API,
            headers={"User-Agent": f"haydar/{__version__}"},
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise ValueError("GitHub release response exceeded the size limit")

        data = json.loads(raw.decode("utf-8"))
        tag = data.get("tag_name")
        if not isinstance(tag, str):
            raise ValueError("GitHub release response has no string tag_name")
        if data.get("prerelease") or data.get("draft") or not re.fullmatch(
            r"v?[0-9]+(?:\.[0-9]+)+", tag
        ):
            return None
        return tag
    except Exception as exc:
        # Keep the public fail-soft contract while retaining bounded diagnostics.
        logger.debug("Update check failed: %s", exc)
        return None


def is_newer(latest: str, current: str) -> bool:
    """Return True iff latest > current using PEP 440 comparison.

    Never raises. A malformed remote tag (not PEP 440, e.g. ``nightly-build``)
    yields ``False`` rather than propagating ``InvalidVersion`` to the update
    banner thread or the CLI.
    """
    try:
        return Version(latest) > Version(current)
    except InvalidVersion:
        return False


def get_release_url(version: str) -> str:
    """Return the fixed-origin GitHub page for a valid PEP 440 release."""
    if not re.fullmatch(r"[a-zA-Z0-9.+_-]+", version):
        raise ValueError(f"Invalid release version: {version!r}")
    try:
        Version(version)
    except InvalidVersion as exc:
        raise ValueError(f"Invalid release version: {version!r}") from exc
    return f"{RELEASES_BASE}/{version}"
