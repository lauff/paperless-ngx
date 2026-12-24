"""Settings that were replaced by the mode of a source (#187).

The update reads them one last time to set the modes. Afterwards they have no
effect any more; a system check says so (``sources.W001``).
"""

from __future__ import annotations

import os

from paperless.settings.parsers import get_bool_from_env

UPLOAD_ENABLED = "PAPERLESS_SOURCES_UPLOAD_ENABLED"
ONEDRIVE_UPLOAD = "PAPERLESS_SOURCES_ONEDRIVE_UPLOAD"
UPLOAD_APPROVAL = "PAPERLESS_SOURCES_UPLOAD_APPROVAL"


def uploads_were_enabled() -> bool:
    return get_bool_from_env(UPLOAD_ENABLED, "false")


def onedrive_uploads_were_enabled() -> bool:
    return uploads_were_enabled() and get_bool_from_env(ONEDRIVE_UPLOAD, "false")


def obsolete_variables() -> list[str]:
    """Those that are still set."""
    names = (UPLOAD_ENABLED, ONEDRIVE_UPLOAD, UPLOAD_APPROVAL)
    return [name for name in names if name in os.environ]
