from __future__ import annotations

import binascii
import struct
from pathlib import Path

import pytest


ASSET_DIR = Path(__file__).parents[2] / "frontend" / "src" / "assets"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def validate_png(path: Path) -> tuple[int, int]:
    value = path.read_bytes()
    assert value.startswith(PNG_SIGNATURE), f"{path.name} has an invalid PNG signature"

    offset = len(PNG_SIGNATURE)
    width = height = 0
    saw_iend = False
    while offset < len(value):
        assert offset + 12 <= len(value), f"{path.name} has a truncated chunk header"
        length = struct.unpack(">I", value[offset : offset + 4])[0]
        chunk_type = value[offset + 4 : offset + 8]
        data_start = offset + 8
        data_end = data_start + length
        crc_end = data_end + 4
        assert crc_end <= len(value), f"{path.name} has a truncated {chunk_type!r} chunk"

        stored_crc = struct.unpack(">I", value[data_end:crc_end])[0]
        computed_crc = binascii.crc32(chunk_type)
        computed_crc = binascii.crc32(value[data_start:data_end], computed_crc) & 0xFFFFFFFF
        assert stored_crc == computed_crc, f"{path.name} has a corrupt {chunk_type!r} chunk"

        if chunk_type == b"IHDR":
            assert length == 13, f"{path.name} has an invalid IHDR"
            width, height = struct.unpack(">II", value[data_start : data_start + 8])
        if chunk_type == b"IEND":
            saw_iend = True
            assert crc_end == len(value), f"{path.name} contains bytes after IEND"
            break
        offset = crc_end

    assert saw_iend, f"{path.name} is missing IEND"
    assert width > 0 and height > 0, f"{path.name} has invalid dimensions"
    return width, height


@pytest.mark.parametrize("filename", ["prism-logo.png", "evidence-prism.png"])
def test_critical_frontend_png_is_complete(filename: str) -> None:
    width, height = validate_png(ASSET_DIR / filename)
    assert (width, height) == (1254, 1254)
