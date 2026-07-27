"""Deterministic Markdown/plain-text blocks with character-offset locators."""

from __future__ import annotations

import re
from dataclasses import dataclass
from uuid import UUID, uuid5

from .contracts import BlockType, ParsedBlock, TextLocator
from .html_blocks import normalize_text, sha256_bytes, sha256_text
from .text_decoding import decode_text_bytes


BLOCK_NAMESPACE = UUID("399fbca3-4c3d-4f09-8da0-7dc5ae4f2ef6")
HEADING = re.compile(r"^#{1,6}\s+")
LIST_ITEM = re.compile(r"^(?:[-*+]\s+|\d+[.)]\s+)")
QUOTE = re.compile(r"^>\s?")
TABLE_SEPARATOR = re.compile(r"^\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?$")


@dataclass(frozen=True, slots=True)
class TextReplayResult:
    matched: bool
    reason: str
    actual_text: str | None = None


def _line_type(stripped: str, in_code: bool) -> BlockType | None:
    if not stripped:
        return None
    if stripped.startswith("```") or stripped.startswith("~~~") or in_code:
        return BlockType.CODE
    if HEADING.match(stripped):
        return BlockType.HEADING
    if LIST_ITEM.match(stripped):
        return BlockType.LIST_ITEM
    if QUOTE.match(stripped):
        return BlockType.QUOTE
    if "|" in stripped and (stripped.startswith("|") or stripped.endswith("|")):
        return BlockType.TABLE_ROW
    return BlockType.PARAGRAPH


def parse_text_blocks(
    raw_text: bytes | str,
    *,
    source_id: str,
    artifact_id: UUID,
    parser_version: str = "0.1.0",
    content_type: str | None = None,
) -> list[ParsedBlock]:
    raw_bytes = raw_text if isinstance(raw_text, bytes) else raw_text.encode("utf-8")
    decoded = decode_text_bytes(raw_bytes, content_type=content_type)
    source = decoded.text
    artifact_hash = sha256_bytes(raw_bytes)
    lines = source.splitlines(keepends=True)
    blocks: list[ParsedBlock] = []
    pending_start: int | None = None
    pending_end = 0
    pending_type: BlockType | None = None
    offset = 0
    in_code = False

    def emit() -> None:
        nonlocal pending_start, pending_end, pending_type
        if pending_start is None or pending_type is None:
            return
        start = pending_start
        end = pending_end
        while end > start and source[end - 1] in "\r\n":
            end -= 1
        exact = source[start:end]
        normalized = normalize_text(exact)
        if normalized and not (pending_type is BlockType.TABLE_ROW and TABLE_SEPARATOR.match(normalized)):
            sequence = len(blocks)
            block_id = uuid5(
                BLOCK_NAMESPACE,
                f"{artifact_id}:{sequence}:{pending_type.value}:{start}:{end}:{sha256_text(normalized)}",
            )
            blocks.append(
                ParsedBlock(
                    id=block_id,
                    source_id=source_id,
                    artifact_id=artifact_id,
                    parser="trusted-text-blocks",
                    parser_version=parser_version,
                    block_type=pending_type,
                    text=exact,
                    normalized_text=normalized,
                    text_sha256=sha256_text(normalized),
                    sequence=sequence,
                    locator=TextLocator(
                        artifact_sha256=artifact_hash,
                        encoding=decoded.encoding,
                        decoding_lossless=decoded.lossless,
                        text_start=start,
                        text_end=end,
                        exact_quote=exact,
                        prefix=source[max(0, start - 48) : start],
                        suffix=source[end : end + 48],
                    ),
                )
            )
        pending_start = None
        pending_end = 0
        pending_type = None

    for line in lines:
        line_start = offset
        offset += len(line)
        stripped = line.strip()
        line_type = _line_type(stripped, in_code)
        if not stripped:
            emit()
            continue
        if stripped.startswith(("```", "~~~")):
            if not in_code:
                emit()
                in_code = True
                pending_start = line_start
                pending_type = BlockType.CODE
                pending_end = offset
            else:
                pending_end = offset
                emit()
                in_code = False
            continue
        if in_code:
            pending_end = offset
            continue
        assert line_type is not None
        if line_type is BlockType.PARAGRAPH and pending_type is BlockType.PARAGRAPH:
            pending_end = offset
            continue
        emit()
        pending_start = line_start
        pending_end = offset
        pending_type = line_type
    emit()
    return blocks


def replay_text_locator(raw_text: bytes | str, locator: TextLocator) -> TextReplayResult:
    raw_bytes = raw_text if isinstance(raw_text, bytes) else raw_text.encode("utf-8")
    if sha256_bytes(raw_bytes) != locator.artifact_sha256:
        return TextReplayResult(False, "artifact_hash_mismatch")
    source = decode_text_bytes(
        raw_bytes, forced_encoding=locator.encoding
    ).text
    if locator.text_end > len(source) or locator.text_start > locator.text_end:
        return TextReplayResult(False, "offset_out_of_bounds")
    actual = source[locator.text_start : locator.text_end]
    if actual != locator.exact_quote:
        return TextReplayResult(False, "quote_mismatch", actual)
    return TextReplayResult(True, "matched", actual)
