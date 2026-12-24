"""Create new files in OneDrive/SharePoint (#31).

It always uses the conflict behavior ``fail``: if the name is taken, Graph
refuses the upload (``NameTaken``) and the existing file stays untouched; the
caller picks another name. Missing folders on the path are created by Graph.

Files up to :data:`SIMPLE_UPLOAD_LIMIT` are sent in one ``PUT``, larger ones
through an upload session in chunks (multiples of 320 KiB as Graph
requires). A failed chunk is retried from the offset the session expects
(``nextExpectedRanges``); if that does not help, the session is cancelled so
no partial file remains.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import quote

import httpx

from sources.exceptions import ItemNotFound
from sources.exceptions import NameTaken
from sources.exceptions import SourceUnavailable
from sources.exceptions import Throttled
from sources_onedrive.client import parse_retry_after
from sources_onedrive.moving import translated_errors

if TYPE_CHECKING:
    from pathlib import Path

    from sources_onedrive.client import GraphClient

logger = logging.getLogger("paperless.sources.onedrive")

CONFLICT = "fail"  # never "replace"
SIMPLE_UPLOAD_LIMIT = 4 * 1024 * 1024
CHUNK_UNIT = 320 * 1024
CHUNK_SIZE = 32 * CHUNK_UNIT  # 10 MiB
MAX_CHUNK_ATTEMPTS = 4


def _quote_path(path: str) -> str:
    return quote(path, safe="/")


def upload_file(
    client: GraphClient,
    drive_id: str,
    target: str,
    file: Path,
    *,
    chunk_size: int | None = None,
) -> dict[str, Any]:
    """Upload ``file`` to the drive path ``target`` (``/a/b/name.pdf``).

    Returns the Graph item of the **new** file.
    """
    base = f"/drives/{quote(drive_id, safe='')}/root:{_quote_path(target)}:"
    size = file.stat().st_size
    if size <= SIMPLE_UPLOAD_LIMIT:
        with translated_errors(target):
            response = client.request(
                "PUT",
                f"{base}/content",
                params={"@microsoft.graph.conflictBehavior": CONFLICT},
                content=file.read_bytes(),
                headers={"Content-Type": "application/octet-stream"},
            )
        return response.json()
    chunk_size = chunk_size or CHUNK_SIZE
    if chunk_size % CHUNK_UNIT:
        msg = "chunk_size must be a multiple of 320 KiB"
        raise ValueError(msg)
    with translated_errors(target):
        session = client.request(
            "POST",
            f"{base}/createUploadSession",
            json={"item": {"@microsoft.graph.conflictBehavior": CONFLICT}},
        ).json()
    upload_url = session["uploadUrl"]
    try:
        return _send_chunks(client, upload_url, file, size, chunk_size)
    except BaseException:
        _cancel(client, upload_url)
        raise


def _expected_offset(client: GraphClient, upload_url: str) -> int | None:
    """Offset the session expects next (``nextExpectedRanges``)."""
    try:
        response = client.request("GET", upload_url)
        ranges = response.json().get("nextExpectedRanges") or []
    except ItemNotFound as exc:
        msg = "The upload session expired or was cancelled"
        raise SourceUnavailable(msg) from exc
    except (SourceUnavailable, ValueError):
        return None
    if not ranges:
        return None
    try:
        return int(str(ranges[0]).split("-")[0])
    except ValueError:
        return None


def _send_chunks(
    client: GraphClient,
    upload_url: str,
    file: Path,
    size: int,
    chunk_size: int,
) -> dict[str, Any]:
    offset = 0
    failures = 0
    with file.open("rb") as handle:
        while True:
            handle.seek(offset)
            data = handle.read(chunk_size)
            end = offset + len(data) - 1
            try:
                response = client._http.put(  # no token: pre-authenticated URL
                    upload_url,
                    content=data,
                    headers={
                        "Content-Length": str(len(data)),
                        "Content-Range": f"bytes {offset}-{end}/{size}",
                    },
                )
            except httpx.TransportError as exc:
                response = None
                error: str = type(exc).__name__
            else:
                error = f"HTTP {response.status_code}"
            if response is not None and response.status_code in {200, 201}:
                return response.json()
            if response is not None and response.status_code == 202:
                failures = 0
                offset = end + 1
                ranges = response.json().get("nextExpectedRanges") or []
                if ranges:
                    offset = int(str(ranges[0]).split("-")[0])
                continue
            if response is not None and response.status_code == 409:
                raise NameTaken("The name was taken during the upload")
            if response is not None and response.status_code == 404:
                msg = "The upload session expired or was cancelled"
                raise SourceUnavailable(msg)
            failures += 1
            if failures >= MAX_CHUNK_ATTEMPTS:
                if response is not None and response.status_code in {429, 503}:
                    raise Throttled(
                        parse_retry_after(response.headers.get("Retry-After")),
                        f"Upload throttled: {error}",
                    )
                msg = f"Upload failed at byte {offset}: {error}"
                raise SourceUnavailable(msg)
            logger.info("Upload chunk at byte %d failed (%s), retrying", offset, error)
            wait = (
                parse_retry_after(response.headers.get("Retry-After"))
                if response is not None
                else None
            )
            client.sleep(wait if wait is not None else 2 ** (failures - 1))
            expected = _expected_offset(client, upload_url)
            if expected is not None:
                offset = expected


def _cancel(client: GraphClient, upload_url: str) -> None:
    try:
        client._http.delete(upload_url)
    except httpx.HTTPError:  # pragma: no cover - best effort
        logger.warning("Could not cancel upload session")
