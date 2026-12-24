"""Creating, moving and removing files in a local folder (#191).

``rename()`` replaces an existing target without a word on Linux. Everything
here goes through :func:`rename_no_replace` instead, which never does.
"""

from __future__ import annotations

import ctypes
import errno
import logging
import os
import stat
from contextlib import contextmanager
from typing import TYPE_CHECKING

from sources.exceptions import FileLocked
from sources.exceptions import ItemNotFound
from sources.exceptions import NameTaken
from sources.exceptions import NotAtomic
from sources.exceptions import OperationRefused
from sources.exceptions import SourceUnavailable

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

logger = logging.getLogger("paperless.sources.local")

_AT_FDCWD = -100
_RENAME_NOREPLACE = 1

#: The file system or kernel does not know the operation.
_UNSUPPORTED = frozenset(
    {
        errno.ENOSYS,
        errno.EINVAL,
        errno.EOPNOTSUPP,
        errno.EPERM,  # hard links on FAT, SMB ...
        errno.EMLINK,
    },
)


def _renameat2(old: Path, new: Path) -> None:
    """``renameat2(RENAME_NOREPLACE)``; raises ``OSError``."""
    try:
        function = ctypes.CDLL(None, use_errno=True).renameat2
    except (AttributeError, OSError):
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS)) from None
    result = function(
        ctypes.c_int(_AT_FDCWD),
        ctypes.c_char_p(os.fsencode(old)),
        ctypes.c_int(_AT_FDCWD),
        ctypes.c_char_p(os.fsencode(new)),
        ctypes.c_uint(_RENAME_NOREPLACE),
    )
    if result != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(new))


def _link_and_unlink(old: Path, new: Path) -> None:
    """A hard link never replaces a file. Interrupted in between, the file has
    both names, see :func:`rename_no_replace`."""
    os.link(old, new, follow_symlinks=False)
    old.unlink()


def _reserve_and_replace(old: Path, new: Path) -> None:
    """Take the name with an empty file, then replace exactly that file."""
    handle = os.open(new, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        reserved = os.fstat(handle)
    finally:
        os.close(handle)
    try:
        current = new.lstat()
        if (current.st_ino, current.st_size) != (reserved.st_ino, 0):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(new))
        old.rename(new)
    except BaseException:
        current = new.lstat()
        if (current.st_ino, current.st_size) == (reserved.st_ino, 0):
            new.unlink()
        raise


def _same_file(old: Path, new: Path) -> bool:
    try:
        return os.path.samestat(old.lstat(), new.lstat())
    except OSError:
        return False


def _two_names(old: Path, new: Path) -> bool:
    """Whether the same file really has both names (hard link), and not one that
    a case-insensitive file system finds under both spellings."""
    if old.lstat().st_nlink < 2:
        return False
    if not old.parent.samefile(new.parent):
        return True
    return {old.name, new.name} <= {path.name for path in old.parent.iterdir()}


def rename_no_replace(old: Path, new: Path) -> None:
    """Rename ``old`` to ``new``; ``FileExistsError`` if ``new`` exists.

    If both names already are the same file, only the old name is removed:
    either an earlier attempt was interrupted, or the names differ only in case
    on a file system that ignores it.
    """
    if _same_file(old, new):
        if _two_names(old, new):
            old.unlink()
        else:
            old.rename(new)
        return
    for attempt in (_renameat2, _link_and_unlink):
        try:
            attempt(old, new)
        except OSError as exc:
            if exc.errno not in _UNSUPPORTED:
                raise
        else:
            return
    _reserve_and_replace(old, new)


def checked_folder(root: Path, folder: str) -> Path:
    """The real path of ``folder`` below ``root``.

    Symbolic links are refused: the scan does not follow them, so a file behind
    one would disappear from the index.
    """
    path = root
    for part in folder.split("/"):
        if not part:
            continue
        path = path / part
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            continue
        except NotADirectoryError:
            break
        if stat.S_ISLNK(mode):
            msg = f"The folder {folder} contains a symbolic link."
            raise OperationRefused(msg)
        if not stat.S_ISDIR(mode):
            msg = f"There is a file in the place of the folder {folder}."
            raise OperationRefused(msg)
    return path


@contextmanager
def created_folder(path: Path) -> Iterator[None]:
    """Create ``path`` with its parents; remove what was created on failure."""
    missing = []
    current = path
    while not current.is_dir():
        missing.append(current)
        current = current.parent
    created: list[Path] = []
    try:
        for folder in reversed(missing):
            try:
                folder.mkdir()
            except FileExistsError:
                continue
            created.append(folder)
        yield
    except BaseException:
        for folder in reversed(created):
            try:
                folder.rmdir()
            except OSError:  # somebody else uses it
                break
        raise


@contextmanager
def translated_errors(path: str) -> Iterator[None]:
    """Turn ``OSError`` into the errors of the adapter interface."""
    try:
        yield
    except FileExistsError as exc:
        raise NameTaken(path) from exc
    except FileNotFoundError as exc:
        raise ItemNotFound(path) from exc
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        if exc.errno in {errno.EACCES, errno.EPERM, errno.EROFS}:
            msg = (
                f"Paperless may not write to the folder ({reason}). It must be "
                "mounted writable, and the Paperless user needs write access."
            )
            raise OperationRefused(msg) from exc
        if exc.errno == errno.EXDEV:
            msg = "The target folder is on another file system."
            raise NotAtomic(msg) from exc
        if exc.errno in {errno.ENAMETOOLONG, errno.EINVAL, errno.EILSEQ}:
            msg = f"The file system does not allow this name ({reason})."
            raise OperationRefused(msg) from exc
        if exc.errno in {errno.EBUSY, errno.ETXTBSY}:
            raise FileLocked(f"The file is in use ({reason})") from exc
        raise SourceUnavailable(f"{path}: {reason}") from exc
