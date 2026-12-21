"""SHA-256 and QuickXorHash."""

from __future__ import annotations

import base64
import hashlib
import io
import random
from typing import TYPE_CHECKING

import pytest

from sources.hashing import QuickXorHash
from sources.hashing import hash_file
from sources.hashing import hash_stream
from sources.hashing import quickxor_bytes

if TYPE_CHECKING:
    from pathlib import Path


def reference_quickxor(data: bytes) -> str:
    """Direct port of Microsoft's reference C# QuickXorHash, used as oracle."""
    width, shift, bits_in_last_cell = 160, 11, 32
    cells = [0, 0, 0]
    vector_array_index = 0
    vector_offset = 0
    mask64 = (1 << 64) - 1
    for i in range(min(len(data), width)):
        is_last = vector_array_index == len(cells) - 1
        bits_in_cell = bits_in_last_cell if is_last else 64
        if vector_offset <= bits_in_cell - 8:
            for j in range(i, len(data), width):
                cells[vector_array_index] ^= (data[j] << vector_offset) & mask64
        else:
            index1 = vector_array_index
            index2 = 0 if is_last else vector_array_index + 1
            low = bits_in_cell - vector_offset
            xored = 0
            for j in range(i, len(data), width):
                xored ^= data[j]
            cells[index1] ^= (xored << vector_offset) & mask64
            cells[index2] ^= xored >> low
        vector_offset += shift
        while vector_offset >= bits_in_cell:
            vector_array_index = 0 if is_last else vector_array_index + 1
            vector_offset -= bits_in_cell
            is_last = vector_array_index == len(cells) - 1
            bits_in_cell = bits_in_last_cell if is_last else 64
    out = bytearray(20)
    out[0:8] = cells[0].to_bytes(8, "little")
    out[8:16] = cells[1].to_bytes(8, "little")
    out[16:20] = (cells[2] & 0xFFFFFFFF).to_bytes(4, "little")
    for i, b in enumerate(len(data).to_bytes(8, "little")):
        out[12 + i] ^= b
    return base64.b64encode(bytes(out)).decode()


class TestQuickXorHash:
    def test_empty(self) -> None:
        assert quickxor_bytes(b"") == base64.b64encode(bytes(20)).decode()
        assert quickxor_bytes(b"") == reference_quickxor(b"")

    @pytest.mark.parametrize(
        "size",
        [1, 2, 7, 8, 19, 20, 21, 159, 160, 161, 320, 1000, 4099],
    )
    def test_matches_reference(self, size: int) -> None:
        data = random.Random(size).randbytes(size)
        assert quickxor_bytes(data) == reference_quickxor(data)

    def test_known_text(self) -> None:
        data = b"The quick brown fox jumps over the lazy dog"
        assert quickxor_bytes(data) == reference_quickxor(data)

    @pytest.mark.parametrize("chunk", [1, 3, 159, 160, 161, 1000])
    def test_incremental_equals_one_shot(self, chunk: int) -> None:
        data = random.Random(chunk).randbytes(5000)
        h = QuickXorHash()
        for i in range(0, len(data), chunk):
            h.update(data[i : i + chunk])
        assert h.b64digest() == quickxor_bytes(data)
        h.update(b"")
        assert h.b64digest() == quickxor_bytes(data)

    def test_differs_for_different_content(self) -> None:
        assert quickxor_bytes(b"a") != quickxor_bytes(b"b")
        assert quickxor_bytes(b"ab") != quickxor_bytes(b"ba")
        # same XOR content at same position but different length
        assert quickxor_bytes(b"a") != quickxor_bytes(b"a\x00")

    def test_digest_length(self) -> None:
        assert len(QuickXorHash().digest()) == 20


class TestHashStreamAndFile:
    def test_hash_stream(self) -> None:
        data = random.Random(1).randbytes(9_000_001)
        sha, qx, size = hash_stream(io.BytesIO(data))
        assert sha == hashlib.sha256(data).hexdigest()
        assert qx == quickxor_bytes(data)
        assert size == len(data)

    def test_hash_file(self, tmp_path: Path) -> None:
        f = tmp_path / "f.bin"
        f.write_bytes(b"hello")
        assert hash_file(f) == (
            hashlib.sha256(b"hello").hexdigest(),
            quickxor_bytes(b"hello"),
            5,
        )
