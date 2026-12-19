"""Shared path-prefix matching for ``CLEANARR_WEBHOOK_IGNORED_PATH_PREFIXES``.

The webhook proxy and the webhook app both skip events whose media path is
under a configured prefix. Prefixes and event paths go through the same
normalization so Windows/UNC prefixes (``D:\\Media\\Kids``) match event paths
reported with either separator, and the root prefix ``/`` is kept instead of
collapsing to an empty string (cleanarr#137).
"""

from __future__ import annotations

from typing import Any, Iterable

IGNORED_PATH_PREFIXES_ENV = "CLEANARR_WEBHOOK_IGNORED_PATH_PREFIXES"


def normalize_path(value: Any) -> str:
    """Backslashes to slashes, casefolded, trailing separators dropped.

    The filesystem root stays ``/``. Non-strings and blanks become ``""``.
    """
    if not isinstance(value, str):
        return ""
    text = value.strip().replace("\\", "/").casefold()
    if not text:
        return ""
    stripped = text.rstrip("/")
    return stripped or "/"


def parse_ignored_prefixes(raw: Any) -> tuple[str, ...]:
    """Parse a comma-separated prefix list into unique normalized prefixes."""
    prefixes: list[str] = []
    for item in str(raw or "").split(","):
        normalized = normalize_path(item)
        if normalized and normalized not in prefixes:
            prefixes.append(normalized)
    return tuple(prefixes)


def matching_prefix(path: Any, prefixes: Iterable[str]) -> str:
    """Return the first prefix ``path`` equals or sits under, else ``""``.

    Matching is by whole path segments: ``/media/kids`` covers
    ``/media/kids/x.mkv`` but not ``/media/kidsfoo``. The root prefix ``/``
    covers every absolute path.
    """
    target = normalize_path(path)
    if not target:
        return ""
    for prefix in prefixes:
        base = normalize_path(prefix)
        if not base:
            continue
        if base == "/":
            if target.startswith("/"):
                return base
            continue
        if target == base or target.startswith(base + "/"):
            return base
    return ""
