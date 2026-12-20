"""Data passed between the connect views and adapters.

Adapters with ``capabilities.interactive_auth`` implement the class methods
``start_auth``, ``finish_auth``, ``list_available_drives`` and
``list_folders`` of :class:`~sources.adapters.SourceAdapter` and return these
objects. The views in :mod:`sources.views` own the HTTP side (state, session,
redirects) so adapters stay stateless.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from typing import Any


@dataclass(frozen=True, slots=True)
class AuthStart:
    """Where to send the browser, plus data to keep until the callback
    (e.g. a PKCE code verifier). ``session_data`` is stored server side."""

    authorize_url: str
    session_data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AccountInfo:
    """Result of a completed sign-in. ``credentials`` are stored encrypted.

    Accounts are matched by ``(adapter_type, tenant_id, username)``: a second
    sign-in with the same account replaces its credentials (re-auth).
    """

    name: str
    kind: str
    tenant_id: str = ""
    username: str = ""
    credentials: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass(frozen=True, slots=True)
class AvailableDrive:
    """A drive or library of an account that can be added as a source.

    ``kind`` is a ``SourceDrive.Kind`` value.
    """

    external_id: str
    name: str
    kind: str
    web_url: str = ""
    site_name: str = ""


@dataclass(frozen=True, slots=True)
class FolderEntry:
    """A folder inside a drive, ``path`` in source-path form."""

    name: str
    path: str
