"""Move, rename and remove files in OneDrive/SharePoint (#191).

A move is one request (``PATCH`` of name and parent), so it either happens
completely or not at all. It carries the ETag of the file (``If-Match``) and the
conflict behavior ``fail``: a file that was changed meanwhile is not moved, and
no other file is ever replaced. Deleted files go to Microsoft's recycle bin.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import quote

from sources.exceptions import FileChanged
from sources.exceptions import FileLocked
from sources.exceptions import NameTaken
from sources.exceptions import OperationRefused
from sources.exceptions import SourceError
from sources_onedrive.client import GraphError

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sources_onedrive.client import GraphClient

logger = logging.getLogger("paperless.sources.onedrive")

CONFLICT = "@microsoft.graph.conflictBehavior"
PAGE_SIZE = 999


@contextmanager
def translated_errors(what: str) -> Iterator[None]:
    """Turn Graph's answers into the errors of the adapter interface."""
    try:
        yield
    except GraphError as exc:
        if exc.status == 409:
            raise NameTaken(what) from exc
        if exc.status == 412:
            raise FileChanged(what) from exc
        if exc.status == 423:
            raise FileLocked("The file is locked or checked out.") from exc
        if exc.status in {400, 403}:
            raise OperationRefused(str(exc)) from exc
        raise


def drive_url(drive_id: str, suffix: str) -> str:
    return f"/drives/{quote(drive_id, safe='')}{suffix}"


def item_url(drive_id: str, item_id: str, suffix: str = "") -> str:
    return drive_url(drive_id, f"/items/{quote(item_id, safe='')}{suffix}")


def find(client: GraphClient, drive_id: str, path: str) -> dict[str, Any] | None:
    """The item at the drive path ``path``, or ``None``."""
    suffix = "/root" if path == "/" else f"/root:{quote(path, safe='/')}:"
    response = client.request("GET", drive_url(drive_id, suffix), not_found_ok=True)
    return None if response.status_code == 404 else response.json()


def children(
    client: GraphClient,
    drive_id: str,
    path: str,
) -> Iterator[dict[str, Any]]:
    suffix = "/root" if path == "/" else f"/root:{quote(path, safe='/')}:"
    yield from client.paginate(
        drive_url(drive_id, f"{suffix}/children"),
        params={"$top": PAGE_SIZE},
    )


def _create_folder(
    client: GraphClient,
    drive_id: str,
    parent_id: str,
    name: str,
) -> dict[str, Any]:
    return client.request(
        "POST",
        item_url(drive_id, parent_id, "/children"),
        json={"name": name, "folder": {}, CONFLICT: "fail"},
    ).json()


@contextmanager
def existing_folder(
    client: GraphClient,
    drive_id: str,
    path: str,
) -> Iterator[str]:
    """ID of the folder ``path``, which is created if it is missing.

    Folders created here are removed again if the block fails.
    """
    missing: list[str] = []
    current = path
    while (folder := find(client, drive_id, current)) is None:
        current, _, name = current.rpartition("/")
        current = current or "/"
        missing.append(name)
    created: list[str] = []
    try:
        if "folder" not in folder and "root" not in folder:
            msg = f"There is a file in the place of the folder {current}."
            raise OperationRefused(msg)
        parent_id = folder["id"]
        for name in reversed(missing):
            current = f"{current.rstrip('/')}/{name}"
            try:
                with translated_errors(current):
                    parent_id = _create_folder(client, drive_id, parent_id, name)["id"]
            except NameTaken:  # created by somebody else meanwhile
                folder = find(client, drive_id, current)
                if folder is None or "folder" not in folder:
                    raise OperationRefused(
                        f"The folder {current} cannot be created.",
                    ) from None
                parent_id = folder["id"]
            else:
                created.append(parent_id)
        yield parent_id
    except BaseException:
        _remove_folders(client, drive_id, created)
        raise


def _remove_folders(client: GraphClient, drive_id: str, created: list[str]) -> None:
    for folder_id in reversed(created):
        try:
            folder = client.get_json(item_url(drive_id, folder_id))
            if folder.get("folder", {}).get("childCount", 1):
                return  # somebody else uses it
            client.request(
                "DELETE",
                item_url(drive_id, folder_id),
                headers={"If-Match": folder["eTag"]},
            )
        except SourceError:
            logger.warning("Could not remove an unused new folder", exc_info=True)
            return


def move_item(
    client: GraphClient,
    drive_id: str,
    item_id: str,
    *,
    etag: str,
    name: str,
    parent_id: str | None,
) -> dict[str, Any]:
    """Rename the item, and move it to ``parent_id`` unless that is ``None``."""
    body: dict[str, Any] = {"name": name, CONFLICT: "fail"}
    if parent_id is not None:
        body["parentReference"] = {"id": parent_id}
    with translated_errors(name):
        return client.request(
            "PATCH",
            item_url(drive_id, item_id),
            json=body,
            headers={"If-Match": etag},
        ).json()


def restore_item(
    client: GraphClient,
    item_id: str,
    *,
    name: str,
    parent_id: str,
) -> None:
    """Out of the recycle bin of a personal OneDrive (the only one supported)."""
    with translated_errors(name):
        client.request(
            "POST",
            f"/me/drive/items/{quote(item_id, safe='')}/restore",
            json={"parentReference": {"id": parent_id}, "name": name},
        )


def delete_item(client: GraphClient, drive_id: str, item_id: str, *, etag: str) -> None:
    with translated_errors(item_id):
        client.request(
            "DELETE",
            item_url(drive_id, item_id),
            headers={"If-Match": etag},
        )
