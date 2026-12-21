"""Translation of Windows paths into source paths of a share."""

from __future__ import annotations

import re
import unicodedata

#: ``C:\...``, ``C:/...`` or a UNC path ``\\server\share\...``.
_WINDOWS_ABSOLUTE = re.compile(r"^(?:[A-Za-z]:[\\/]|[\\/]{2}[^\\/]+[\\/][^\\/]+)")


def is_windows_absolute(value: str) -> bool:
    return bool(_WINDOWS_ABSOLUTE.match(value))


def _canonical(value: str) -> str:
    """Slashes, no duplicates, no trailing slash, NFC; keeps case."""
    unc = value.startswith(("\\\\", "//"))
    parts = [p for p in re.split(r"[\\/]+", value) if p not in {"", "."}]
    joined = "/".join(parts)
    return unicodedata.normalize("NFC", ("//" if unc else "") + joined)


def windows_to_source_path(native: str, native_root: str) -> str | None:
    """Translate ``native`` (may contain glob characters) below ``native_root``.

    Windows paths compare case-insensitively. Returns ``None`` if ``native``
    is no absolute Windows path, and raises ``ValueError`` if it is one but
    lies outside the share (or the share's folder is unknown).
    """
    if not is_windows_absolute(native):
        return None
    if not native_root or not is_windows_absolute(native_root):
        msg = f"{native} cannot be translated: the folder of this share on the PC is unknown"
        raise ValueError(msg)
    if ".." in re.split(r"[\\/]+", native):
        msg = f"{native} must not contain '..'"
        raise ValueError(msg)
    path = _canonical(native)
    root = _canonical(native_root)
    if path.casefold() == root.casefold():
        return "/"
    prefix = root + "/"
    if path.casefold().startswith(prefix.casefold()):
        return "/" + path[len(prefix) :]
    msg = f"{native} is outside the shared folder {native_root}"
    raise ValueError(msg)
