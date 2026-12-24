"""Errors raised by source adapters. The core handles these uniformly."""

from __future__ import annotations


class SourceError(Exception):
    """Base class of all adapter errors."""


class SourceUnavailable(SourceError):
    """The source cannot be reached right now (network, mount missing ...)."""


class SourceOffline(SourceUnavailable):
    """The source is switched off or disconnected (e.g. a PC with the Windows
    agent). Expected, not an error: a sync run is skipped and reported as
    offline instead of failed."""


class ItemNotFound(SourceError):
    """The requested file does not exist (any more) in the source."""


class AuthExpired(SourceError):
    """Credentials are no longer valid; the user has to sign in again."""


class Throttled(SourceError):
    """The source asks to slow down. Retry after ``retry_after`` seconds."""

    def __init__(self, retry_after: float | None = None, message: str = "") -> None:
        self.retry_after = retry_after
        super().__init__(message or f"Throttled, retry after {retry_after}s")


class UploadNotSupported(SourceError):
    """The adapter cannot create files."""


class NameTaken(SourceError):
    """Another file already has the name. Nothing was changed."""


class FileChanged(SourceError):
    """The file is not the one the caller knows any more; sync first."""


class FileLocked(SourceError):
    """The file is open, locked or checked out. Try again later."""


class OperationRefused(SourceError):
    """The source does not carry out the operation, and trying again does not
    help (mode, missing rights, a name it does not allow)."""


class NotAtomic(OperationRefused):
    """The file can't be moved there in one step (e.g. another file system).

    Nothing was changed; the core copies and verifies the file instead.
    """


class RestoreByHand(OperationRefused):
    """Paperless can't restore the file, only the user can, in the recycle bin."""


class PreviewNotSupported(SourceError):
    """The adapter cannot list the paths of a source without syncing it."""


class ConnectNotSupported(SourceError):
    """The adapter has no interactive sign-in or drive discovery."""


class UnknownAdapter(SourceError):
    """No adapter is registered for the requested type key."""
