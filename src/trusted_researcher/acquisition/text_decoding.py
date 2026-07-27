"""Deterministic decoding for multilingual public text artifacts."""

from __future__ import annotations

import codecs
import re
from dataclasses import dataclass

from charset_normalizer import from_bytes


_CHARSET = re.compile(r"(?:^|;)\s*charset\s*=\s*[\"']?([^;\"'\s]+)", re.I)
_BOMS: tuple[tuple[bytes, str], ...] = (
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF8, "utf-8-sig"),
    (codecs.BOM_UTF16_BE, "utf-16"),
    (codecs.BOM_UTF16_LE, "utf-16"),
)


@dataclass(frozen=True, slots=True)
class DecodedText:
    text: str
    encoding: str
    decision_source: str
    confidence: float
    lossless: bool
    replacement_character_count: int


def _decode(body: bytes, encoding: str, source: str, confidence: float) -> DecodedText | None:
    try:
        text = body.decode(encoding, errors="strict")
    except (LookupError, UnicodeDecodeError):
        return None
    return DecodedText(
        text=text,
        encoding=encoding,
        decision_source=source,
        confidence=confidence,
        lossless=True,
        replacement_character_count=0,
    )


def decode_text_bytes(
    body: bytes,
    *,
    content_type: str | None = None,
    forced_encoding: str | None = None,
) -> DecodedText:
    if forced_encoding:
        decoded = _decode(body, forced_encoding, "locator_encoding", 1.0)
        if decoded is not None:
            return decoded
    for marker, encoding in _BOMS:
        if body.startswith(marker):
            decoded = _decode(body, encoding, "byte_order_mark", 1.0)
            if decoded is not None:
                return decoded
    if content_type:
        match = _CHARSET.search(content_type)
        if match:
            decoded = _decode(body, match.group(1), "content_type_charset", 0.99)
            if decoded is not None:
                return decoded
    decoded = _decode(body, "utf-8-sig", "valid_utf8", 0.98)
    if decoded is not None:
        return decoded
    best = from_bytes(body).best()
    if best is not None and best.encoding:
        decoded = _decode(
            body,
            best.encoding,
            "charset_normalizer",
            max(0.0, min(1.0, 1.0 - float(best.chaos))),
        )
        if decoded is not None:
            return decoded
    text = body.decode("utf-8", errors="replace")
    replacement_count = text.count("\ufffd")
    return DecodedText(
        text=text,
        encoding="utf-8",
        decision_source="replacement_fallback",
        confidence=0.0,
        lossless=False,
        replacement_character_count=replacement_count,
    )
