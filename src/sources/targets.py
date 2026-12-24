"""Where the file of a document belongs (#46, #187, #191).

With a storage path, its storage location and rendered path are the target.
Without one, a file in a source is only renamed within its folder, after the
title of the document. The extension never changes.

Everything here only reads: rendering uses upstream's templating, nothing is
moved.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from documents.file_handling import format_filename
from documents.file_handling import generate_filename
from sources import conf
from sources import storage_paths
from sources.adapters import normalize_path
from sources.exceptions import SourceError
from sources.exceptions import UnknownAdapter
from sources.models import SourceDrive
from sources.models import StoragePathTarget
from sources.pathrules import RuleSet

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from documents.models import Document
    from sources.adapters import SourceAdapter
    from sources.models import DocumentLocation

Location = StoragePathTarget.Location

#: Longest file name in bytes that every source accepts, with room for the
#: number of a name conflict.
MAX_NAME_BYTES = 240

#: How many names are tried if ``name (PPL-1)``, ``(PPL-2)`` ... are taken.
MAX_CONFLICTS = 999

#: Upstream's length limit for titles taken from a file name.
TITLE_LENGTH = 127


class TargetError(SourceError):
    """The target of a document is missing or invalid (readable message)."""


class NotAllowed(TargetError):
    """The mode of a source does not allow the operation.

    Not an error: the change stays in paperless, and the file where it is.
    """


@dataclass(frozen=True)
class Target:
    """Where a file goes: ``name`` in ``folder`` (source path) of ``drive``."""

    drive: SourceDrive
    folder: str
    name: str
    #: Into paperless' own storage. ``drive`` is the source of the file then, and
    #: folder and name are a preview: upstream picks the final name.
    to_paperless: bool = False

    @property
    def path(self) -> str:
        return posixpath.join(self.folder, self.name)

    @property
    def display(self) -> str:
        """``/<short name><path>``, the form workflow path filters see."""
        if self.to_paperless:
            return self.path
        return f"/{self.drive.short_name}{self.path}"


# --------------------------------------------------------------------------
# Names
# --------------------------------------------------------------------------

_INVALID = re.compile(r'[\x00-\x1f\x7f<>:"|?*\\/]')
_RESERVED = re.compile(
    r"(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?|desktop\.ini|\.lock",
    re.IGNORECASE,
)


def _shorten(text: str, limit: int) -> str:
    return text.encode()[:limit].decode(errors="ignore")


def clean_segment(segment: str) -> str:
    """A folder or file name that Windows, OneDrive and Linux all accept."""
    cleaned = _INVALID.sub("-", segment)
    if cleaned.startswith("~$"):
        cleaned = f"_{cleaned[2:]}"
    cleaned = _shorten(cleaned.strip().rstrip(". "), MAX_NAME_BYTES).rstrip(". ")
    if _RESERVED.fullmatch(cleaned):
        cleaned = f"_{cleaned}"
    return cleaned


def file_name(stem: str, extension: str) -> str:
    limit = MAX_NAME_BYTES - len(extension.encode())
    return f"{_shorten(stem, limit).rstrip('. ')}{extension}"


def free_names(name: str) -> Iterator[str]:
    """``name``, then ``name (PPL-1)``, ``name (PPL-2)`` ... (owner's rule)."""
    yield name
    stem, extension = posixpath.splitext(name)
    for number in range(1, MAX_CONFLICTS + 1):
        yield f"{stem} (PPL-{number}){extension}"


def is_at(path: str, target: Target) -> bool:
    """Whether the file at ``path`` already is at ``target``, also with a number
    because the name was taken."""
    folder, name = posixpath.split(path)
    if folder != target.folder:
        return False
    if name == target.name:
        return True
    stem, extension = posixpath.splitext(target.name)
    pattern = rf"{re.escape(stem)} \(PPL-[0-9]+\){re.escape(extension)}"
    return re.fullmatch(pattern, name) is not None


def is_current(location: DocumentLocation, target: Target) -> bool:
    """Whether the file already is where it belongs."""
    return (
        not target.to_paperless
        and target.drive.pk == location.drive_id
        and is_at(location.path, target)
    )


# --------------------------------------------------------------------------
# What a document asks for
# --------------------------------------------------------------------------


def title_name(title: str) -> str:
    """The file name (without extension) that a title stands for."""
    return clean_segment(title[:TITLE_LENGTH])


@dataclass(frozen=True)
class Wanted:
    """What decides the target; compared with the last evaluated state.

    ``path`` is a key made of storage location and rendered path, empty if the
    storage path says nothing about the file. ``name`` comes from the title.
    """

    path: str
    name: str
    segments: tuple[str, ...] = ()
    drive: SourceDrive | None = None


def _render(document: Document, template: str) -> tuple[str, ...]:
    rendered = format_filename(document, template)
    if not rendered:
        msg = f"The storage path {template!r} could not be rendered."
        raise TargetError(msg)
    segments = [s for s in rendered.replace("\\", "/").split("/") if s not in {"", "."}]
    if ".." in segments:
        msg = f"The path {rendered!r} must not contain '..'."
        raise TargetError(msg)
    segments = [segment for s in segments if (segment := clean_segment(s))]
    if not segments:
        msg = f"The path {rendered!r} has no file name."
        raise TargetError(msg)
    return tuple(segments)


def wanted(document: Document, *, new_upload: bool = False) -> Wanted:
    """What ``document`` asks for now.

    ``new_upload``: the default upload path counts if there is no storage path.
    Raises :class:`TargetError` if the path can't be rendered.
    """
    name = title_name(document.title)
    stored = bool(document.filename)
    storage_path = document.storage_path
    if storage_path is None:
        template = conf.upload_default_path()
        if not (stored and new_upload and template):
            return Wanted("", name)
        segments = _render(document, template)
        return Wanted(f"default:{'/'.join(segments)}", name, segments)
    target = storage_paths.target_of(storage_path)
    location = target.location if target is not None else Location.CURRENT
    if stored and location != Location.SOURCE:
        return Wanted("", name)  # upstream sorts its own storage
    segments = _render(document, storage_path.path)
    drive = target.drive if target is not None else None
    if location == Location.SOURCE:
        location = str(drive.pk) if drive else f"removed:{target.removed_drive_name}"
    return Wanted(f"{location}:{'/'.join(segments)}", name, segments, drive)


# --------------------------------------------------------------------------
# Target
# --------------------------------------------------------------------------


def upload_target(
    document: Document,
    wish: Wanted,
    *,
    rules: Callable[[SourceDrive], RuleSet] = RuleSet.from_drive,
) -> Target:
    """Target of a file that paperless stores itself.

    ``rules`` returns the path rules of a source (to load them only once).
    """
    if document.versions.exists():
        msg = "A document with several versions can't be moved into a source."
        raise NotAllowed(msg)
    segments = wish.segments
    if document.storage_path is not None:
        drive = _existing_drive(document, wish)
    else:
        short_name, *rest = segments
        segments = tuple(rest)
        drive = (
            SourceDrive.objects.select_related("account")
            .filter(short_name=short_name)
            .first()
        )
        if drive is None:
            msg = (
                f"There is no source with the short name {short_name!r} "
                "(PAPERLESS_SOURCES_UPLOAD_DEFAULT_PATH)."
            )
            raise TargetError(msg)
        if not segments:
            msg = "The path needs a file name after the short name of the source."
            raise TargetError(msg)
    target = _target(drive, segments, document.file_type)
    _check_accepts(drive)
    _check_rules(target, rules)
    return target


def move_target(
    document: Document,
    location: DocumentLocation,
    wish: Wanted,
    *,
    rules: Callable[[SourceDrive], RuleSet] = RuleSet.from_drive,
) -> Target:
    """Target of a file in a source, also in another one or in paperless."""
    extension = posixpath.splitext(location.path)[1]
    drive = location.drive
    if wish.path.startswith(f"{Location.PAPERLESS}:"):
        return _paperless_target(document, drive)
    if wish.path:
        if not wish.path.startswith(f"{Location.CURRENT}:"):
            drive = _existing_drive(document, wish)
        target = _target(drive, wish.segments, extension)
    else:
        if not wish.name:
            msg = "The title can't be used as a file name."
            raise TargetError(msg)
        target = Target(
            drive,
            posixpath.dirname(location.path),
            file_name(wish.name, extension),
        )
    if is_current(location, target):
        return target
    _check_may_leave(location.drive)
    if drive.pk != location.drive_id:
        _check_accepts(drive)
    _check_rules(target, rules)
    return target


def _paperless_target(document: Document, drive: SourceDrive) -> Target:
    """Upstream decides where files in paperless' own storage go."""
    if document.versions.exists():
        msg = (
            "A document with several versions can't be moved into the storage "
            "of Paperless."
        )
        raise NotAllowed(msg)
    _check_may_leave(drive)
    path = PurePosixPath("/") / generate_filename(document)
    return Target(drive, str(path.parent), path.name, to_paperless=True)


def _check_may_leave(drive: SourceDrive) -> None:
    """Whether files may be moved within ``drive`` and out of it."""
    if not drive.may_move:
        msg = f"The mode of the source {drive.name!r} does not allow moving files."
        raise NotAllowed(msg)
    adapter = _adapter(drive)
    if not adapter.capabilities.move:
        msg = f"The source {drive.name!r} can't move files."
        raise NotAllowed(msg)
    _check_sign_in(drive, adapter)


def _check_accepts(drive: SourceDrive) -> None:
    """Whether ``drive`` takes new files."""
    adapter = _adapter(drive)
    if not drive.accepts_files:
        msg = f"The source {drive.name!r} is read only."
        raise NotAllowed(msg)
    _check_sign_in(drive, adapter)
    if not adapter.can_upload():
        msg = f"The source {drive.name!r} does not accept files."
        raise TargetError(msg)


def _existing_drive(document: Document, wish: Wanted) -> SourceDrive:
    if wish.drive is None:
        name = wish.path.split(":")[1]
        msg = (
            f"The source {name!r} of the storage path "
            f"{document.storage_path.name!r} was removed."
        )
        raise TargetError(msg)
    return wish.drive


def _target(
    drive: SourceDrive,
    segments: tuple[str, ...],
    extension: str,
) -> Target:
    *folders, stem = segments
    return Target(
        drive,
        normalize_path("/".join(folders)),
        file_name(stem, extension),
    )


def _adapter(drive: SourceDrive) -> SourceAdapter:
    if not drive.active:
        msg = f"The source {drive.name!r} is inactive."
        raise TargetError(msg)
    try:
        return drive.get_adapter()
    except UnknownAdapter as exc:
        raise TargetError(f"The source {drive.name!r} is not available: {exc}") from exc


def _check_sign_in(drive: SourceDrive, adapter: SourceAdapter) -> None:
    if adapter.needs_sign_in():
        msg = (
            f"The account of the source {drive.name!r} has to sign in again "
            "before files can be written."
        )
        raise TargetError(msg)


def _check_rules(
    target: Target,
    rules: Callable[[SourceDrive], RuleSet],
) -> None:
    if not rules(target.drive).is_included(target.path):
        # The sync would remove the file from the index again right away.
        msg = (
            f"{target.display} is excluded by the path rules of "
            f"{target.drive.name!r}; choose a folder that is indexed."
        )
        raise TargetError(msg)
