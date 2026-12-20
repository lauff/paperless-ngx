"""Streaming downloads from pre-authenticated Graph download URLs (#29).

:class:`DownloadStream` reads a file in chunks without loading it into
memory, resumes with ``Range`` requests after network errors (download URLs
stay valid for about an hour; an expired one is replaced via
``refresh_url``) and checks size and QuickXorHash at the end of a full
download. A mismatch raises :class:`~sources.exceptions.SourceUnavailable`
instead of handing corrupt content to OCR.
"""

from __future__ import annotations

import io
import logging
from typing import TYPE_CHECKING

import httpx

from sources.exceptions import ItemNotFound
from sources.exceptions import SourceUnavailable
from sources.hashing import QuickXorHash

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from sources_onedrive.client import GraphClient

logger = logging.getLogger("paperless.sources.onedrive")

CHUNK = 1024 * 1024
MAX_RESUMES = 3


class DownloadStream(io.RawIOBase):
    """Raw binary stream of a download URL; wrap in ``io.BufferedReader``.

    ``start``/``end`` (inclusive) select a byte range; integrity checks are
    only done for full downloads.
    """

    def __init__(
        self,
        client: GraphClient,
        url: str,
        *,
        size: int | None = None,
        quickxor: str | None = None,
        start: int = 0,
        end: int | None = None,
        refresh_url: Callable[[], str] | None = None,
    ) -> None:
        super().__init__()
        self.client = client
        self.url = url
        self.size = size
        self.quickxor = quickxor
        self.start = start
        self.end = end
        self.refresh_url = refresh_url
        self.position = start
        self.full = start == 0 and end is None
        self._hash = QuickXorHash() if self.full and quickxor else None
        self._buffer = b""
        self._response: httpx.Response | None = None
        self._chunks: Iterator[bytes] | None = None
        self._done = False
        self._resumes = 0
        self._open()

    # --- connection ---

    def _range_header(self) -> dict[str, str]:
        if self.position == 0 and self.end is None:
            return {}
        end = "" if self.end is None else str(self.end)
        return {"Range": f"bytes={self.position}-{end}"}

    def _open(self) -> None:
        response = self.client.stream(self.url, headers=self._range_header())
        status = response.status_code
        if status in {401, 403, 404, 410} and self.refresh_url is not None:
            response.close()
            self.url = self.refresh_url()
            self.refresh_url = None  # only once per stream
            response = self.client.stream(self.url, headers=self._range_header())
            status = response.status_code
        if status in {404, 410}:
            response.close()
            raise ItemNotFound("The file is no longer available for download.")
        if status == 416:
            response.close()
            self._done = True
            self._chunks = iter(())
            return
        if status not in {200, 206}:
            response.close()
            msg = f"Download failed with HTTP {status}"
            raise SourceUnavailable(msg)
        skip = self.position if (status == 200 and self.position) else 0
        self._response = response
        self._chunks = response.iter_bytes()  # as received: resume loses nothing
        while skip > 0:  # server ignored Range: drop what we already have
            chunk = next(self._chunks, b"")
            if not chunk:
                break
            if len(chunk) > skip:
                self._buffer = chunk[skip:]
                skip = 0
            else:
                skip -= len(chunk)

    def _resume(self, exc: Exception) -> None:
        self._resumes += 1
        if self._resumes > MAX_RESUMES:
            msg = f"Download interrupted: {type(exc).__name__}"
            raise SourceUnavailable(msg) from exc
        logger.info(
            "Download interrupted at byte %d (%s), resuming",
            self.position,
            type(exc).__name__,
        )
        self._close_response()
        self._open()

    def _close_response(self) -> None:
        if self._response is not None:
            self._response.close()
            self._response = None

    # --- io.RawIOBase ---

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:  # type: ignore[override]
        if self.closed:
            msg = "read from closed stream"
            raise ValueError(msg)
        while not self._buffer and not self._done:
            try:
                chunk = next(self._chunks) if self._chunks is not None else b""
            except StopIteration:
                self._finish()
                break
            except httpx.TransportError as exc:
                self._resume(exc)
                continue
            if chunk:
                self._buffer = chunk
        if not self._buffer:
            return 0
        n = min(len(b), len(self._buffer))
        data, self._buffer = self._buffer[:n], self._buffer[n:]
        b[:n] = data
        self.position += n
        if self._hash is not None:
            self._hash.update(data)
        return n

    def _finish(self) -> None:
        self._done = True
        self._close_response()
        if not self.full:
            return
        if self.size is not None and self.position != self.size:
            msg = (
                f"Download incomplete: got {self.position} of {self.size} bytes "
                "(file changed or connection lost)"
            )
            raise SourceUnavailable(msg)
        if self._hash is not None and self._hash.b64digest() != self.quickxor:
            msg = "Downloaded content does not match the file's quickXorHash"
            raise SourceUnavailable(msg)

    def close(self) -> None:
        self._close_response()
        super().close()


def open_download(
    client: GraphClient,
    url: str,
    **kwargs,
) -> io.BufferedReader:
    return io.BufferedReader(DownloadStream(client, url, **kwargs), CHUNK)
