"""The ``SourceAdapter`` plugin interface.

Every source of original documents (OneDrive/SharePoint, local folder, later
Google Drive, WebDAV ...) is implemented as an adapter. The core
(:mod:`sources`) only talks to adapters through this interface, so a new
source can be added without touching the core. A guide for writing adapters
is in ``_fork/ADAPTER.md``.

Design rules:

* Adapters never change the **content** of a file and never overwrite one.
  What they may do besides reading depends on the mode of the drive (#187):
  :meth:`SourceAdapter.upload` creates a new file, :meth:`SourceAdapter.move`
  moves or renames one, :meth:`SourceAdapter.delete` removes one, and
  :meth:`SourceAdapter.restore` brings one back. Each checks the mode itself,
  and the contract test suite checks that it does.
* Paths are *source paths*: POSIX style, relative to the source root, with a
  leading ``/`` (``/Finance/2024/invoice.pdf``). See :func:`normalize_path`.
* Only files are reported, never folders.
"""

from __future__ import annotations

import abc
import enum
import posixpath
import shutil
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from typing import BinaryIO
from typing import ClassVar

from sources import conf
from sources.exceptions import ConnectNotSupported
from sources.exceptions import OperationRefused
from sources.exceptions import PreviewNotSupported
from sources.exceptions import RestoreByHand
from sources.exceptions import UploadNotSupported

if TYPE_CHECKING:
    import datetime
    from collections.abc import Iterator

    from sources.connect import AccountInfo
    from sources.connect import AuthStart
    from sources.connect import AvailableDrive
    from sources.connect import FolderEntry


def normalize_path(path: str) -> str:
    """Normalize a source path to the canonical ``/a/b/c`` form.

    Backslashes become slashes, duplicate separators and ``.`` segments are
    removed, a leading ``/`` is added and a trailing one removed. ``..``
    segments that would leave the source root raise ``ValueError``.
    """
    candidate = path.replace("\\", "/")
    if not candidate.startswith("/"):
        candidate = "/" + candidate
    normalized = posixpath.normpath(candidate)
    # posixpath keeps a leading '//' as is (POSIX allows it to be special)
    normalized = "/" + normalized.lstrip("/")
    segments = [s for s in candidate.split("/") if s not in {"", "."}]
    depth = 0
    for segment in segments:
        depth += -1 if segment == ".." else 1
        if depth < 0:
            msg = f"Path leaves the source root: {path!r}"
            raise ValueError(msg)
    return normalized


def checked_name(name: str) -> str:
    """``name`` if it is a plain file name, otherwise ``ValueError``."""
    if not name or "/" in name or "\\" in name or "\0" in name or name in {".", ".."}:
        msg = f"Invalid file name: {name!r}"
        raise ValueError(msg)
    return name


class ChangeType(enum.StrEnum):
    CREATED = "created"
    MODIFIED = "modified"
    MOVED = "moved"
    DELETED = "deleted"


@dataclass(frozen=True, slots=True)
class SourceItem:
    """A file in a source, as reported by an adapter.

    ``external_id`` identifies the file within its drive. For sources with
    stable IDs (``Capabilities.stable_ids``) it survives moves and renames.
    """

    external_id: str
    path: str
    size: int | None = None
    mime_type: str | None = None
    etag: str | None = None
    ctag: str | None = None
    sha256: str | None = None
    source_hash: str | None = None
    modified: datetime.datetime | None = None
    extra: dict[str, Any] = field(default_factory=dict, compare=False, hash=False)

    @property
    def name(self) -> str:
        return posixpath.basename(self.path)

    @property
    def parent(self) -> str:
        return posixpath.dirname(self.path) or "/"


class Removal(enum.StrEnum):
    """Why a file is removed (:meth:`SourceAdapter.delete`)."""

    #: The verified file exists at its new place; completes a move.
    MOVED = "moved"
    #: The same file exists in the target folder; only that one is kept.
    IDENTICAL = "identical"
    #: Its document was deleted. Needs the mode Move-Rename-Delete.
    DOCUMENT = "document"


class RemovedTo(enum.StrEnum):
    """Where a removed file is."""

    #: The recycle bin of the source itself.
    RECYCLE_BIN = "recycle_bin"
    #: The Paperless trash folder of the source.
    TRASH_FOLDER = "trash_folder"
    #: Deleted for good.
    GONE = "gone"


@dataclass(frozen=True, slots=True)
class RemovedFile:
    """A file that :meth:`SourceAdapter.delete` removed.

    Enough to find it again; stored by :mod:`sources.deletion`. ``path`` is the
    place in the trash folder, in a form that only the adapter has to
    understand.
    """

    place: RemovedTo = RemovedTo.GONE
    external_id: str = ""
    path: str = ""
    size: int | None = None
    etag: str = ""


@dataclass(frozen=True, slots=True)
class ChangeEvent:
    """One change of one file. ``old_path`` is set for ``MOVED`` events."""

    type: ChangeType
    item: SourceItem
    old_path: str | None = None


@dataclass(frozen=True, slots=True)
class ChangeBatch:
    """Result of :meth:`SourceAdapter.changes`.

    ``cursor`` is opaque to the core and is passed back on the next call.
    ``reset`` is ``True`` when the batch is a full listing (first run, or the
    old cursor was no longer valid): files known to the core but not listed in
    a reset run (across all pages) are gone. ``has_more`` means the core
    should call again immediately with the new cursor to get the next page.
    """

    events: list[ChangeEvent]
    cursor: str | None
    reset: bool = False
    has_more: bool = False
    #: Only with ``reset``: this page continues a full listing that an
    #: earlier run started and stored the cursor of (e.g. after throttling).
    #: The core then keeps the files it saw in that run instead of starting
    #: over. ``False`` (the default) starts a new full listing.
    resumed: bool = False


@dataclass
class KnownPaths:
    """Result of :meth:`SourceAdapter.known_paths`."""

    paths: Iterator[str]
    #: ``False`` while the first full listing is still running: ``paths``
    #: then holds only the files found so far.
    complete: bool = True


@dataclass(frozen=True, slots=True)
class Capabilities:
    """What an adapter can do. Used by the core to choose code paths."""

    push_notifications: bool = False
    stable_ids: bool = False
    upload: bool = False
    #: ``move``, ``delete``, ``stat``, ``stat_path`` and ``list_folder`` are
    #: implemented.
    move: bool = False
    #: ``delete`` also removes files of deleted documents; ``restore``,
    #: ``find_removed`` and, with a trash folder, ``purge`` are implemented.
    delete: bool = False
    #: Removed files go to a recycle bin of the source. Otherwise a Paperless
    #: trash folder (``drive.trash_folder``) can be switched on.
    recycle_bin: bool = False
    #: ``upload`` picks another name itself if the name is taken, instead of
    #: raising ``NameTaken`` (Windows agent).
    renames_uploads: bool = False
    streaming: bool = True
    #: ``list_paths`` is implemented (rule preview before the first sync).
    preview: bool = False
    #: ``start_auth``/``finish_auth``/``list_available_drives`` are implemented
    #: (accounts are connected through a browser sign-in, e.g. OAuth).
    interactive_auth: bool = False
    #: The mode is set outside paperless (Windows agent: on the PC).
    external_mode: bool = False

    @property
    def modes(self) -> tuple[str, ...]:
        """The modes (``SourceDrive.Mode``) this adapter can carry out."""
        return (
            "read_only",
            *(("upload_only",) if self.upload else ()),
            *(("move_rename",) if self.move else ()),
            *(("move_rename_delete",) if self.move and self.delete else ()),
        )

    @property
    def trash_folder(self) -> bool:
        """Whether a trash folder can be set in paperless."""
        return self.delete and not self.recycle_bin and not self.external_mode


class SourceAdapter(abc.ABC):
    """Base class of all source adapters.

    An adapter instance is bound to one *drive* (a OneDrive, a SharePoint
    library, a local folder ...). ``drive`` is usually a
    ``sources.models.SourceDrive`` but adapters only rely on the attributes
    they document, so tests can pass simple objects.
    """

    #: Unique key used in the registry and stored on accounts, e.g. ``"local"``.
    type_key: ClassVar[str]
    #: Human readable name (UI).
    display_name: ClassVar[str]
    capabilities: ClassVar[Capabilities] = Capabilities()

    def __init__(self, drive: Any) -> None:
        self.drive = drive

    # --- reading changes -------------------------------------------------

    @abc.abstractmethod
    def changes(self, cursor: str | None) -> ChangeBatch:
        """Return changes since ``cursor``.

        ``cursor=None`` (first run) returns every file as ``CREATED`` with
        ``reset=True``. An invalid or expired cursor must also lead to a full
        listing with ``reset=True`` instead of an error.

        Raises :class:`~sources.exceptions.SourceUnavailable`,
        :class:`~sources.exceptions.AuthExpired` or
        :class:`~sources.exceptions.Throttled`.
        """

    # --- reading content -------------------------------------------------

    @abc.abstractmethod
    def open_stream(self, item: SourceItem) -> BinaryIO:
        """Open the file content for reading as a binary stream.

        The caller closes the stream. Raises
        :class:`~sources.exceptions.ItemNotFound` if the file is gone.
        """

    @abc.abstractmethod
    def exists(self, item: SourceItem) -> bool:
        """Whether the file still exists in the source."""

    @contextmanager
    def fetch(self, item: SourceItem) -> Iterator[Path]:
        """Provide the file as a local path for the duration of the block.

        The default implementation copies :meth:`open_stream` into a
        temporary file below ``PAPERLESS_SOURCES_TMP_DIR`` and removes it on
        exit, also on exceptions. Adapters with local files may yield the real
        path instead; callers must treat the path as read-only.
        """
        base = conf.tmp_dir()
        base.mkdir(parents=True, exist_ok=True)
        workdir = Path(tempfile.mkdtemp(prefix="fetch-", dir=base))
        try:
            target = workdir / (item.name or "original")
            with self.open_stream(item) as stream, target.open("wb") as out:
                shutil.copyfileobj(stream, out, length=1024 * 1024)
            yield target
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    # --- writing (new files) ----------------------------------------------

    def upload(self, folder: str, name: str, file: Path) -> SourceItem:
        """Create a **new** file ``name`` in ``folder`` with the content of ``file``.

        Must never overwrite an existing file: if the name is taken it raises
        :class:`~sources.exceptions.NameTaken`, and the caller picks another one
        (with ``capabilities.renames_uploads`` the source does). The file must
        only become visible under its name once it is complete. Missing folders
        are created, and removed again if the upload fails. Only available when
        ``capabilities.upload`` is true.
        """
        raise UploadNotSupported(self.type_key)

    # --- changing existing files (capabilities.move) ------------------------

    def move(self, item: SourceItem, folder: str, name: str) -> SourceItem:
        """Move ``item`` to ``name`` in ``folder``, in one atomic step.

        Returns the file at its new place, with the same ``external_id`` if the
        source has stable IDs. Never replaces a file; missing folders are
        created, and removed again on failure. ``item`` is a file as returned
        by :meth:`stat`.

        Raises :class:`~sources.exceptions.NameTaken`,
        :class:`~sources.exceptions.ItemNotFound`,
        :class:`~sources.exceptions.FileChanged` (it differs from ``item``),
        :class:`~sources.exceptions.FileLocked`,
        :class:`~sources.exceptions.NotAtomic` (only possible by copying, which
        the core does then) or :class:`~sources.exceptions.OperationRefused`,
        all without having changed anything, besides the errors of
        :meth:`changes`.
        """
        raise OperationRefused(self.type_key)

    def move_directly(
        self,
        item: SourceItem,
        target: SourceAdapter,
        folder: str,
        name: str,
    ) -> SourceItem | None:
        """Move ``item`` of this source into the source ``target`` in one step.

        Like :meth:`move`, but returns the file as ``target`` reports it.
        ``None`` if that is not possible: the core copies the file then, checks
        the copy and removes the old file. Only a shortcut, so optional.
        """
        return None

    def discard_upload(self, item: SourceItem) -> None:
        """Remove a file that paperless has just created with :meth:`upload`.

        Called when a move between sources is undone, because the old file was
        changed meanwhile. Allowed in every mode that accepts files, but only as
        long as the file still is the one described by ``item``; same errors as
        :meth:`delete`. With the default the copy stays and is indexed.
        """
        raise OperationRefused(self.type_key)

    def delete(
        self,
        item: SourceItem,
        *,
        reason: Removal = Removal.MOVED,
    ) -> RemovedFile:
        """Remove ``item``, into the recycle bin if the source has one.

        A source without one uses its trash folder, if one is set, unless a move
        is completed (``Removal.MOVED``). ``Removal.DOCUMENT`` needs the mode
        Move-Rename-Delete, the others Move-Rename.

        Only if the file still is the one described by ``item`` (as returned by
        :meth:`stat`); same errors as :meth:`move`. A source that would have to
        delete a file for good although it has a recycle bin or trash folder
        refuses instead.
        """
        raise OperationRefused(self.type_key)

    def find_removed(self, item: SourceItem) -> RemovedFile:
        """Where ``item`` is after a :meth:`delete` whose answer was lost.

        Called if the file is gone and paperless had started to remove it.
        """
        return RemovedFile()

    def restore(self, removed: RemovedFile, folder: str, name: str) -> SourceItem:
        """Bring a removed file back as ``name`` in ``folder``.

        Never replaces a file (:class:`~sources.exceptions.NameTaken`); missing
        folders are created. Raises :class:`~sources.exceptions.ItemNotFound` if
        it is no longer there and :class:`~sources.exceptions.RestoreByHand` if
        only the user can restore it. Needs the mode Move-Rename.
        """
        raise RestoreByHand(self.type_key)

    def purge(self, removed: RemovedFile) -> None:
        """Delete a file in the trash folder for good.

        Never touches anything else, in particular no recycle bin. Needs the
        mode Move-Rename-Delete. No error if the file is gone already.
        """
        raise OperationRefused(self.type_key)

    @property
    def removes_to(self) -> RemovedTo:
        """Where files of deleted documents go (configuration only)."""
        if self.capabilities.recycle_bin:
            return RemovedTo.RECYCLE_BIN
        if getattr(self.drive, "trash_folder", ""):
            return RemovedTo.TRASH_FOLDER
        return RemovedTo.GONE

    def stat(self, item: SourceItem) -> SourceItem:
        """The current state of ``item`` as the source reports it, without
        reading the content. Raises :class:`~sources.exceptions.ItemNotFound`."""
        raise NotImplementedError

    def stat_path(self, path: str) -> SourceItem | None:
        """The file at ``path``, or ``None``."""
        raise NotImplementedError

    def list_folder(self, folder: str) -> list[SourceItem]:
        """The files directly in ``folder``; empty if it does not exist."""
        raise NotImplementedError

    def _check_may_remove(self, reason: Removal) -> None:
        if reason == Removal.DOCUMENT and not self.may_delete:
            msg = "The mode of this source does not allow deleting files."
            raise OperationRefused(msg)
        self._check_may_move()

    def _check_may_move(self) -> None:
        if not self.may_move:
            msg = "The mode of this source does not allow moving files."
            raise OperationRefused(msg)
        if self.needs_sign_in():
            msg = "Sign in to the account again to allow writing."
            raise OperationRefused(msg)

    def can_upload(self) -> bool:
        """Whether this drive accepts uploads right now (configuration only).

        Defaults to ``capabilities.upload`` and the mode of the drive. Adapters
        extend it for per-drive or per-setting switches (e.g. a Windows agent share that
        allows uploads, OneDrive write permissions). Must be cheap and must not
        contact the source: an offline source raises ``SourceUnavailable``
        from :meth:`upload` instead, which is retried.
        """
        return self.capabilities.upload and self.accepts_files

    @property
    def accepts_files(self) -> bool:
        """Whether the mode of the drive allows new files.

        A missing or unknown mode counts as read only.
        """
        return getattr(self.drive, "mode", "read_only") in {
            "upload_only",
            "move_rename",
            "move_rename_delete",
        }

    @property
    def may_move(self) -> bool:
        """Whether the mode of the drive allows moving and renaming files."""
        return getattr(self.drive, "mode", "read_only") in {
            "move_rename",
            "move_rename_delete",
        }

    @property
    def may_delete(self) -> bool:
        """Whether files are deleted together with their documents."""
        return getattr(self.drive, "mode", "read_only") == "move_rename_delete"

    def needs_sign_in(self) -> bool:
        """Whether the account must sign in again before the mode takes effect,
        because it has no write permission yet. No network call."""
        return False

    # --- health -----------------------------------------------------------

    def warnings(self) -> list[str]:
        """Non-fatal problems to show in the sync status (e.g. a writable
        mount). The sync stores them in ``SyncState.warnings``."""
        return []

    def web_url(self, item: SourceItem) -> str | None:
        """Link that opens the file in the source's own web UI (e.g. "Open in
        OneDrive"), or ``None``. Shown with the document's locations; must be
        cheap (no network call per item if avoidable)."""
        return None

    # --- path rules support ----------------------------------------------

    def native_to_source_path(self, native: str) -> str | None:
        """Translate a native absolute path (file system path, web URL ...)
        into a source path, or return ``None`` if ``native`` is not a native
        form this adapter understands.

        Raise ``ValueError`` if ``native`` is a native form of this adapter
        but lies outside the source. Used by the path rule engine (#64).
        """
        return None

    # --- preview ------------------------------------------------------------

    #: Set by callers that serve an HTTP request (rule preview): the adapter
    #: must not sleep long on throttling but raise
    #: :class:`~sources.exceptions.Throttled` instead.
    interactive: bool = False

    def known_paths(self, limit: int | None = None) -> KnownPaths | None:
        """File paths the adapter already knows from earlier syncs, without
        asking the source; ``None`` if it keeps no such state.

        The rule preview of a saved drive prefers this over
        :meth:`list_paths`, so editing rules does not list a large source
        again and again. Optional; the default returns ``None``.
        """
        return None

    def list_paths(self, limit: int | None = None) -> Iterator[str]:
        """Yield the source paths of all files, at most ``limit``.

        Used for the path rule preview before a drive is saved or synced, so
        it must be cheap and side-effect free: no hashing, no stored state,
        no cursor. Paths are normalized (:func:`normalize_path`), only files
        are reported. Path rules are applied by the caller, not here. Only
        available when ``capabilities.preview`` is true; raises
        :class:`~sources.exceptions.PreviewNotSupported` otherwise.
        """
        raise PreviewNotSupported(self.type_key)

    # --- connecting accounts (optional, see sources.connect) ----------------
    #
    # Class methods, because they run before a drive (or an account) exists.
    # The adapter stays stateless: the view creates ``state``, keeps
    # ``AuthStart.session_data`` in the user's session and passes it back.

    @classmethod
    def start_auth(
        cls,
        *,
        redirect_uri: str,
        state: str,
        kind: str | None = None,
        write: bool = False,
    ) -> AuthStart:
        """Begin a browser sign-in. ``kind`` is a ``SourceAccount.Kind`` value.

        ``write``: a source of the account is not read only, so ask for write
        permissions as well.
        """
        raise ConnectNotSupported(cls.type_key)

    @classmethod
    def finish_auth(
        cls,
        *,
        redirect_uri: str,
        params: dict[str, str],
        session_data: dict[str, Any],
    ) -> AccountInfo:
        """Complete the sign-in with the callback's query ``params``.

        Raises :class:`~sources.exceptions.AuthExpired` or ``ValueError``
        with a readable message.
        """
        raise ConnectNotSupported(cls.type_key)

    @classmethod
    def admin_consent_url(
        cls,
        *,
        redirect_uri: str,
        state: str,
        tenant: str,
        write: bool = False,
    ) -> str:
        """URL where a tenant admin grants consent (business accounts)."""
        raise ConnectNotSupported(cls.type_key)

    @classmethod
    def list_available_drives(
        cls,
        account: Any,
        *,
        search: str | None = None,
    ) -> list[AvailableDrive]:
        """Drives and libraries of ``account`` that can be added as sources."""
        raise ConnectNotSupported(cls.type_key)

    @classmethod
    def list_folders(
        cls,
        account: Any,
        drive_external_id: str,
        path: str = "/",
    ) -> list[FolderEntry]:
        """Sub folders of ``path`` in a drive, for choosing the root folder."""
        raise ConnectNotSupported(cls.type_key)
