"""Content hashes used to group duplicates across sources.

* SHA-256, computed by paperless whenever it reads a file.
* QuickXorHash, the hash OneDrive/SharePoint report for every file
  (``file.hashes.quickXorHash`` in Microsoft Graph). Computing it for local
  files lets a local copy and a OneDrive copy of the same content be grouped
  without downloading the OneDrive file.

QuickXorHash: every input byte at offset ``k`` is XORed into a 160-bit
register at bit position ``(k * 11) mod 160`` (wrapping around), then the
little-endian 64-bit file length is XORed into the last 8 bytes; the result
is base64 encoded. Bytes with the same ``k mod 160`` land on the same bit
position, so they are XOR-reduced with numpy first, which makes the hash as
fast as reading the file.
"""

from __future__ import annotations

import base64
import hashlib
from typing import TYPE_CHECKING
from typing import BinaryIO

import numpy as np

if TYPE_CHECKING:
    from pathlib import Path

WIDTH_BITS = 160
SHIFT = 11
_MASK = (1 << WIDTH_BITS) - 1
CHUNK_SIZE = 1024 * 1024 * 4  # multiple of 160 is not required


class QuickXorHash:
    """Incremental QuickXorHash (same interface style as ``hashlib``)."""

    def __init__(self) -> None:
        self._acc = np.zeros(WIDTH_BITS, dtype=np.uint8)
        self._length = 0

    def update(self, data: bytes | bytearray | memoryview) -> None:
        if not data:
            return
        arr = np.frombuffer(data, dtype=np.uint8)
        start = self._length % WIDTH_BITS
        # Align the chunk to the global offset by left-padding with zeros
        # (XOR with 0 is a no-op), then pad to a multiple of 160.
        total = start + arr.size
        padded_len = -(-total // WIDTH_BITS) * WIDTH_BITS
        buf = np.zeros(padded_len, dtype=np.uint8)
        buf[start : start + arr.size] = arr
        self._acc ^= np.bitwise_xor.reduce(buf.reshape(-1, WIDTH_BITS), axis=0)
        self._length += arr.size

    def digest(self) -> bytes:
        register = 0
        for position, value in enumerate(self._acc.tolist()):
            if not value:
                continue
            shift = (position * SHIFT) % WIDTH_BITS
            v = value << shift
            register ^= (v & _MASK) | (v >> WIDTH_BITS)
        out = bytearray(register.to_bytes(WIDTH_BITS // 8, "little"))
        for i, b in enumerate(self._length.to_bytes(8, "little")):
            out[WIDTH_BITS // 8 - 8 + i] ^= b
        return bytes(out)

    def b64digest(self) -> str:
        return base64.b64encode(self.digest()).decode("ascii")


def quickxor_bytes(data: bytes) -> str:
    h = QuickXorHash()
    h.update(data)
    return h.b64digest()


def hash_stream(stream: BinaryIO) -> tuple[str, str, int]:
    """Read ``stream`` once; return (sha256 hex, quickXorHash b64, size)."""
    sha = hashlib.sha256()
    qx = QuickXorHash()
    size = 0
    while chunk := stream.read(CHUNK_SIZE):
        sha.update(chunk)
        qx.update(chunk)
        size += len(chunk)
    return sha.hexdigest(), qx.b64digest(), size


def hash_file(path: Path) -> tuple[str, str, int]:
    """(sha256 hex, quickXorHash b64, size) of the file at ``path``."""
    with path.open("rb") as stream:
        return hash_stream(stream)
