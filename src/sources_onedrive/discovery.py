"""Find the drives of a Microsoft account (#27).

* the user's own OneDrive (``/me/drive``) and any other drives of the user
  (``/me/drives``),
* SharePoint document libraries of followed sites (``/me/followedSites``)
  or of sites found by a search term or a pasted SharePoint URL
  (``/sites?search=``, ``/sites/{host}:/sites/{path}``),
* sub folders of a drive, to choose a root folder.

Personal accounts have no SharePoint; site lookups that Graph rejects for
them are skipped instead of failing the whole listing.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import quote
from urllib.parse import unquote
from urllib.parse import urlsplit

from sources.adapters import normalize_path
from sources.exceptions import ItemNotFound
from sources_onedrive.client import GraphError

if TYPE_CHECKING:
    from sources_onedrive.client import GraphClient

logger = logging.getLogger("paperless.sources.onedrive")

KIND_ONEDRIVE = "onedrive"
KIND_SHAREPOINT = "sharepoint"
MAX_SITES = 50


@dataclass(frozen=True, slots=True)
class DriveInfo:
    external_id: str
    name: str
    kind: str
    web_url: str = ""
    site_name: str = ""


@dataclass(frozen=True, slots=True)
class FolderInfo:
    name: str
    path: str


def _drive_info(data: dict[str, Any], site_name: str = "") -> DriveInfo:
    drive_type = data.get("driveType", "")
    kind = KIND_SHAREPOINT if drive_type == "documentLibrary" else KIND_ONEDRIVE
    name = data.get("name") or ("OneDrive" if kind == KIND_ONEDRIVE else "Documents")
    return DriveInfo(
        external_id=data["id"],
        name=name,
        kind=kind,
        web_url=data.get("webUrl", ""),
        site_name=site_name,
    )


def _site_drives(client: GraphClient, site: dict[str, Any]) -> list[DriveInfo]:
    name = site.get("displayName") or site.get("name") or ""
    try:
        drives = list(client.paginate(f"/sites/{site['id']}/drives"))
    except (GraphError, ItemNotFound) as exc:
        logger.info("Cannot list libraries of site %s: %s", name, exc)
        return []
    return [_drive_info(d, site_name=name) for d in drives]


def _sites_by_url(client: GraphClient, url: str) -> list[dict[str, Any]]:
    """Site of a pasted SharePoint URL (site, library or file URL)."""
    parts = urlsplit(url)
    if not parts.hostname or not parts.hostname.endswith(".sharepoint.com"):
        return []
    segments = [unquote(s) for s in parts.path.split("/") if s]
    # /sites/<name>/... or /teams/<name>/...; the root site has no prefix
    if len(segments) >= 2 and segments[0].lower() in {"sites", "teams"}:
        site_path = f"/{segments[0]}/{segments[1]}"
        try:
            return [
                client.get_json(f"/sites/{parts.hostname}:{quote(site_path)}"),
            ]
        except (GraphError, ItemNotFound):
            return []
    try:
        return [client.get_json(f"/sites/{parts.hostname}")]
    except (GraphError, ItemNotFound):
        return []


def search_sites(client: GraphClient, search: str) -> list[dict[str, Any]]:
    term = search.strip()
    if term.lower().startswith(("https://", "http://")):
        return _sites_by_url(client, term)
    try:
        return list(client.paginate("/sites", params={"search": term}, limit=MAX_SITES))
    except GraphError as exc:
        logger.info("SharePoint site search not available: %s", exc)
        return []


def followed_sites(client: GraphClient) -> list[dict[str, Any]]:
    try:
        return list(client.paginate("/me/followedSites", limit=MAX_SITES))
    except (GraphError, ItemNotFound) as exc:
        # personal accounts, or the tenant does not allow it
        logger.info("Followed sites not available: %s", exc)
        return []


def list_drives(client: GraphClient, *, search: str | None = None) -> list[DriveInfo]:
    """Drives that can be added for the account behind ``client``.

    Without ``search``: own drives plus libraries of followed sites. With
    ``search``: libraries of matching sites (or of a pasted SharePoint URL).
    """
    result: list[DriveInfo] = []
    if search:
        sites = search_sites(client, search)
    else:
        own = client.get_json("/me/drive")
        result.append(_drive_info(own))
        try:
            others = list(client.paginate("/me/drives"))
        except GraphError:
            others = []
        result.extend(_drive_info(d) for d in others if d.get("id") != own["id"])
        sites = followed_sites(client)
    for site in sites:
        result.extend(_site_drives(client, site))
    unique: dict[str, DriveInfo] = {}
    for drive in result:
        unique.setdefault(drive.external_id, drive)
    return list(unique.values())


def list_folders(
    client: GraphClient,
    drive_id: str,
    path: str = "/",
) -> list[FolderInfo]:
    """Direct sub folders of ``path`` in a drive, sorted by name."""
    path = normalize_path(path or "/")
    base = f"/drives/{drive_id}/root"
    url = f"{base}/children" if path == "/" else f"{base}:{quote(path)}:/children"
    folders = [
        FolderInfo(
            name=entry["name"],
            path=(path.rstrip("/") + "/" + entry["name"]),
        )
        for entry in client.paginate(url)
        if "folder" in entry
    ]
    return sorted(folders, key=lambda f: f.name.casefold())
