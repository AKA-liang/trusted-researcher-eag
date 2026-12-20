"""Safe, dependency-light normalization for modern Office Open XML files.

The normalized Markdown becomes a child artifact of the immutable raw OOXML
file, so the existing text-block locator and replay machinery can be reused.
Legacy binary ``.doc/.xls/.ppt`` files deliberately remain unsupported.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from io import BytesIO
import re
from typing import Callable, Literal
from uuid import NAMESPACE_URL, UUID, uuid5
from zipfile import BadZipFile, ZipFile

from lxml import etree

from .contracts import BlockType, OfficeLocator, ParsedBlock
from .html_blocks import ReplayResult, normalize_text, sha256_text


_OFFICE_KINDS = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "application/vnd.ms-word.document.macroenabled.12": "docx",
    "application/vnd.ms-excel.sheet.macroenabled.12": "xlsx",
    "application/vnd.ms-powerpoint.presentation.macroenabled.12": "pptx",
}


class OfficeExtractionError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class OfficeDocument:
    kind: str
    markdown: bytes
    item_count: int
    section_count: int
    truncated: bool


@dataclass(frozen=True, slots=True)
class OfficeItem:
    part_name: str
    item_kind: Literal["paragraph", "cell", "comment", "alt_text", "chart_text"]
    item_index: int
    item_key: str
    section_label: str
    text: str
    block_type: BlockType


@dataclass(frozen=True, slots=True)
class OfficeExtractionResult:
    kind: Literal["docx", "xlsx", "pptx"]
    blocks: tuple[ParsedBlock, ...]
    part_count: int
    item_count: int
    truncated: bool


PARSER_NAME = "eag-ooxml"
PARSER_VERSION = "0.2.0"


def _parser() -> etree.XMLParser:
    return etree.XMLParser(resolve_entities=False, no_network=True, recover=False, huge_tree=False)


def _text(element: etree._Element) -> str:
    return " ".join("".join(element.itertext()).split())


def _safe_members(
    archive: ZipFile,
    *,
    max_uncompressed_bytes: int,
    progress_callback: Callable[[str, dict[str, object]], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> dict[str, bytes]:
    members: dict[str, bytes] = {}
    total = 0
    infos = archive.infolist()
    if len(infos) > 20_000:
        raise OfficeExtractionError("office_archive_too_many_members", "OOXML archive has too many members")
    for index, info in enumerate(infos, start=1):
        if should_cancel is not None and should_cancel():
            raise OfficeExtractionError("extraction_cancelled", "OOXML extraction cancelled")
        name = info.filename.replace("\\", "/")
        if name.startswith("/") or ".." in name.split("/"):
            raise OfficeExtractionError("office_archive_unsafe_path", f"unsafe OOXML member: {name}")
        total += info.file_size
        if total > max_uncompressed_bytes:
            raise OfficeExtractionError(
                "office_archive_too_large",
                f"OOXML uncompressed size exceeds {max_uncompressed_bytes} bytes",
            )
        if info.compress_size and info.file_size / info.compress_size > 1_000:
            raise OfficeExtractionError("office_archive_suspicious_ratio", f"suspicious member ratio: {name}")
        members[name] = archive.read(info)
        if progress_callback is not None and (index == len(infos) or index % 100 == 0):
            progress_callback(
                "office_archive_progress",
                {"member_count": index, "total_members": len(infos), "uncompressed_bytes": total},
            )
    return members


def detect_office_kind(body: bytes, content_type: str) -> str | None:
    normalized = content_type.split(";", 1)[0].strip().casefold()
    if normalized in _OFFICE_KINDS:
        return _OFFICE_KINDS[normalized]
    if not body.startswith(b"PK"):
        return None
    try:
        with ZipFile(BytesIO(body)) as archive:
            names = set(archive.namelist())
    except (BadZipFile, OSError):
        return None
    if "word/document.xml" in names:
        return "docx"
    if "xl/workbook.xml" in names:
        return "xlsx"
    if "ppt/presentation.xml" in names:
        return "pptx"
    return None


def _docx(
    members: dict[str, bytes], *, max_items: int,
    progress_callback: Callable[[str, dict[str, object]], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> OfficeDocument:
    raw = members.get("word/document.xml")
    if raw is None:
        raise OfficeExtractionError("docx_document_missing", "word/document.xml is missing")
    root = etree.fromstring(raw, parser=_parser())
    lines = ["# Word document"]
    count = 0
    truncated = False
    for paragraph in root.xpath("//*[local-name()='p']"):
        if should_cancel is not None and should_cancel():
            raise OfficeExtractionError("extraction_cancelled", "DOCX extraction cancelled")
        value = " ".join(
            text.strip()
            for text in paragraph.xpath(".//*[local-name()='t']/text()")
            if text.strip()
        )
        if not value:
            continue
        if count >= max_items:
            truncated = True
            break
        lines.append(value)
        count += 1
        if progress_callback is not None and count % 500 == 0:
            progress_callback("office_item_progress", {"kind": "docx", "item_count": count})
    return OfficeDocument("docx", ("\n\n".join(lines) + "\n").encode(), count, 1, truncated)


def _column_index(reference: str) -> int:
    letters = re.match(r"[A-Z]+", reference.upper())
    if not letters:
        return 0
    value = 0
    for character in letters.group(0):
        value = value * 26 + ord(character) - 64
    return value - 1


def _xlsx(
    members: dict[str, bytes], *, max_items: int,
    progress_callback: Callable[[str, dict[str, object]], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> OfficeDocument:
    shared: list[str] = []
    if "xl/sharedStrings.xml" in members:
        root = etree.fromstring(members["xl/sharedStrings.xml"], parser=_parser())
        shared = [_text(item) for item in root.xpath("//*[local-name()='si']")]
    sheets = sorted(
        (name for name in members if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", name)),
        key=lambda name: int(re.search(r"(\d+)", name).group(1)),
    )
    lines = ["# Spreadsheet"]
    count = 0
    truncated = False
    for sheet_number, name in enumerate(sheets, start=1):
        lines.append(f"## Sheet {sheet_number}")
        root = etree.fromstring(members[name], parser=_parser())
        for row in root.xpath("//*[local-name()='sheetData']/*[local-name()='row']"):
            if should_cancel is not None and should_cancel():
                raise OfficeExtractionError("extraction_cancelled", "XLSX extraction cancelled")
            values: dict[int, str] = {}
            for cell in row.xpath("./*[local-name()='c']"):
                reference = cell.get("r", "")
                kind = cell.get("t", "")
                raw_values = cell.xpath("./*[local-name()='v']/text()")
                inline = cell.xpath(".//*[local-name()='is']//*[local-name()='t']/text()")
                formula = cell.xpath("./*[local-name()='f']/text()")
                value = " ".join(inline).strip() if inline else (raw_values[0] if raw_values else "")
                if kind == "s" and value:
                    try:
                        value = shared[int(value)]
                    except (ValueError, IndexError):
                        value = f"[invalid shared string {value}]"
                if kind == "b" and value:
                    value = "TRUE" if value == "1" else "FALSE"
                if formula:
                    value = f"={formula[0]} -> {value}" if value else f"={formula[0]}"
                if value:
                    values[_column_index(reference)] = value
            if not values:
                continue
            if count >= max_items:
                truncated = True
                break
            width = max(values) + 1
            lines.append("| " + " | ".join(values.get(index, "") for index in range(width)) + " |")
            count += 1
            if progress_callback is not None and count % 500 == 0:
                progress_callback("office_item_progress", {"kind": "xlsx", "item_count": count})
        if truncated:
            break
    return OfficeDocument("xlsx", ("\n".join(lines) + "\n").encode(), count, len(sheets), truncated)


def _pptx(
    members: dict[str, bytes], *, max_items: int,
    progress_callback: Callable[[str, dict[str, object]], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> OfficeDocument:
    slides = sorted(
        (name for name in members if re.fullmatch(r"ppt/slides/slide\d+\.xml", name)),
        key=lambda name: int(re.search(r"(\d+)", name).group(1)),
    )
    lines = ["# Presentation"]
    count = 0
    truncated = False
    for slide_number, name in enumerate(slides, start=1):
        if should_cancel is not None and should_cancel():
            raise OfficeExtractionError("extraction_cancelled", "PPTX extraction cancelled")
        lines.append(f"## Slide {slide_number}")
        root = etree.fromstring(members[name], parser=_parser())
        for paragraph in root.xpath("//*[local-name()='p']"):
            value = " ".join(
                text.strip()
                for text in paragraph.xpath(".//*[local-name()='t']/text()")
                if text.strip()
            )
            if not value:
                continue
            if count >= max_items:
                truncated = True
                break
            lines.append(value)
            count += 1
        if truncated:
            break
        if progress_callback is not None:
            progress_callback(
                "office_section_completed",
                {"kind": "pptx", "section_number": slide_number, "section_count": len(slides)},
            )
    return OfficeDocument("pptx", ("\n\n".join(lines) + "\n").encode(), count, len(slides), truncated)


def normalize_office_document(
    body: bytes,
    content_type: str,
    *,
    max_items: int = 100_000,
    max_uncompressed_bytes: int = 200_000_000,
    progress_callback: Callable[[str, dict[str, object]], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> OfficeDocument:
    kind = detect_office_kind(body, content_type)
    if kind is None:
        raise OfficeExtractionError("unsupported_office_format", "not a supported OOXML document")
    try:
        with ZipFile(BytesIO(body)) as archive:
            members = _safe_members(
                archive,
                max_uncompressed_bytes=max_uncompressed_bytes,
                progress_callback=progress_callback,
                should_cancel=should_cancel,
            )
    except BadZipFile as error:
        raise OfficeExtractionError("office_archive_invalid", str(error)) from error
    if kind == "docx":
        return _docx(
            members, max_items=max_items,
            progress_callback=progress_callback, should_cancel=should_cancel,
        )
    if kind == "xlsx":
        return _xlsx(
            members, max_items=max_items,
            progress_callback=progress_callback, should_cancel=should_cancel,
        )
    return _pptx(
        members, max_items=max_items,
        progress_callback=progress_callback, should_cancel=should_cancel,
    )


def _xml_root(members: dict[str, bytes], name: str) -> etree._Element | None:
    raw = members.get(name)
    if raw is None:
        return None
    try:
        return etree.fromstring(raw, parser=_parser())
    except etree.XMLSyntaxError as error:
        raise OfficeExtractionError("office_xml_invalid", f"invalid OOXML part: {name}") from error


def _part_number(name: str) -> int:
    match = re.search(r"(\d+)(?=\.xml$)", name)
    return int(match.group(1)) if match else 0


def _paragraph_text(element: etree._Element) -> str:
    return normalize_text(" ".join(str(value) for value in element.xpath(".//*[local-name()='t']/text()")))


def _alt_text_items(root: etree._Element, part_name: str, section: str) -> list[OfficeItem]:
    items: list[OfficeItem] = []
    for element in root.xpath("//*[@descr or @title]"):
        values = [element.get("descr", ""), element.get("title", "")]
        text = normalize_text(" ".join(value for value in values if value))
        if not text:
            continue
        index = len(items)
        key = element.get("id") or element.get("name") or f"alt-{index}"
        items.append(OfficeItem(part_name, "alt_text", index, str(key), section, text, BlockType.CAPTION))
    return items


def _docx_items(members: dict[str, bytes]) -> list[OfficeItem]:
    content_parts = [
        name
        for name in members
        if name == "word/document.xml"
        or re.fullmatch(r"word/(?:header|footer)\d+\.xml", name)
        or name in {"word/footnotes.xml", "word/endnotes.xml", "word/comments.xml"}
    ]
    priority = {"word/document.xml": 0, "word/footnotes.xml": 2, "word/endnotes.xml": 3, "word/comments.xml": 4}
    content_parts.sort(key=lambda name: (priority.get(name, 1), _part_number(name), name))
    items: list[OfficeItem] = []
    for part_name in content_parts:
        root = _xml_root(members, part_name)
        if root is None:
            continue
        section = part_name.removeprefix("word/").removesuffix(".xml")
        paragraph_index = 0
        for paragraph in root.xpath("//*[local-name()='p']"):
            text = _paragraph_text(paragraph)
            if not text:
                continue
            kind: Literal["paragraph", "comment"] = "comment" if part_name == "word/comments.xml" else "paragraph"
            parent_comment = next(iter(paragraph.iterancestors()), None)
            comment_id = None
            if kind == "comment":
                for ancestor in paragraph.iterancestors():
                    if etree.QName(ancestor).localname == "comment":
                        comment_id = next((value for key, value in ancestor.attrib.items() if etree.QName(key).localname == "id"), None)
                        break
            key = f"comment-{comment_id}-p{paragraph_index}" if comment_id is not None else f"p{paragraph_index}"
            items.append(OfficeItem(part_name, kind, paragraph_index, key, section, text, BlockType.PARAGRAPH))
            paragraph_index += 1
        items.extend(_alt_text_items(root, part_name, section))
    return items


def _shared_strings(members: dict[str, bytes]) -> list[str]:
    root = _xml_root(members, "xl/sharedStrings.xml")
    if root is None:
        return []
    return [normalize_text(" ".join(item.xpath(".//*[local-name()='t']/text()"))) for item in root.xpath("//*[local-name()='si']")]


def _xlsx_cell_text(cell: etree._Element, shared: list[str]) -> str:
    kind = cell.get("t", "")
    inline = cell.xpath(".//*[local-name()='is']//*[local-name()='t']/text()")
    raw_values = cell.xpath("./*[local-name()='v']/text()")
    formula = cell.xpath("./*[local-name()='f']/text()")
    value = normalize_text(" ".join(inline)) if inline else (str(raw_values[0]).strip() if raw_values else "")
    if kind == "s" and value:
        try:
            value = shared[int(value)]
        except (ValueError, IndexError):
            value = f"[invalid shared string {value}]"
    elif kind == "b" and value:
        value = "TRUE" if value == "1" else "FALSE"
    if formula:
        value = f"={formula[0]} -> {value}" if value else f"={formula[0]}"
    return normalize_text(value)


def _xlsx_items(members: dict[str, bytes]) -> list[OfficeItem]:
    shared = _shared_strings(members)
    items: list[OfficeItem] = []
    sheet_parts = sorted(
        (name for name in members if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", name)),
        key=lambda name: (_part_number(name), name),
    )
    for sheet_number, part_name in enumerate(sheet_parts, start=1):
        root = _xml_root(members, part_name)
        if root is None:
            continue
        section = f"Sheet {sheet_number}"
        cell_index = 0
        for cell in root.xpath("//*[local-name()='sheetData']//*[local-name()='c']"):
            text = _xlsx_cell_text(cell, shared)
            if not text:
                continue
            reference = cell.get("r") or f"cell-{cell_index}"
            items.append(OfficeItem(part_name, "cell", cell_index, reference, section, text, BlockType.TABLE_ROW))
            cell_index += 1
    for part_name in sorted(name for name in members if re.fullmatch(r"xl/comments\d+\.xml", name)):
        root = _xml_root(members, part_name)
        if root is None:
            continue
        for index, comment in enumerate(root.xpath("//*[local-name()='comment']")):
            text = normalize_text(" ".join(comment.xpath(".//*[local-name()='t']/text()")))
            if text:
                items.append(OfficeItem(part_name, "comment", index, comment.get("ref") or f"comment-{index}", "Comments", text, BlockType.QUOTE))
    chart_parts = sorted(name for name in members if re.fullmatch(r"xl/charts/chart\d+\.xml", name))
    for part_name in chart_parts:
        root = _xml_root(members, part_name)
        if root is None:
            continue
        for index, paragraph in enumerate(root.xpath("//*[local-name()='p']")):
            text = _paragraph_text(paragraph)
            if text:
                items.append(OfficeItem(part_name, "chart_text", index, f"chart-p{index}", part_name, text, BlockType.CAPTION))
        items.extend(_alt_text_items(root, part_name, part_name))
    return items


def _pptx_items(members: dict[str, bytes]) -> list[OfficeItem]:
    patterns = (
        r"ppt/slides/slide\d+\.xml",
        r"ppt/notesSlides/notesSlide\d+\.xml",
        r"ppt/comments/comment\d+\.xml",
        r"ppt/charts/chart\d+\.xml",
        r"ppt/diagrams/data\d+\.xml",
    )
    part_names = sorted(
        (name for name in members if any(re.fullmatch(pattern, name) for pattern in patterns)),
        key=lambda name: (name.split("/")[1], _part_number(name), name),
    )
    items: list[OfficeItem] = []
    for part_name in part_names:
        root = _xml_root(members, part_name)
        if root is None:
            continue
        section = part_name.removeprefix("ppt/").removesuffix(".xml")
        is_comment = "/comments/" in part_name
        is_chart = "/charts/" in part_name or "/diagrams/" in part_name
        paragraph_index = 0
        for paragraph in root.xpath("//*[local-name()='p']"):
            text = _paragraph_text(paragraph)
            if not text:
                continue
            item_kind: Literal["paragraph", "comment", "chart_text"] = "comment" if is_comment else "chart_text" if is_chart else "paragraph"
            block_type = BlockType.QUOTE if is_comment else BlockType.CAPTION if is_chart else BlockType.PARAGRAPH
            items.append(OfficeItem(part_name, item_kind, paragraph_index, f"p{paragraph_index}", section, text, block_type))
            paragraph_index += 1
        # Some PowerPoint comments store text directly below a comment node.
        if is_comment and paragraph_index == 0:
            for index, comment in enumerate(root.xpath("//*[local-name()='cm' or local-name()='comment']")):
                text = normalize_text(" ".join(comment.itertext()))
                if text:
                    items.append(OfficeItem(part_name, "comment", index, f"comment-{index}", section, text, BlockType.QUOTE))
        items.extend(_alt_text_items(root, part_name, section))
    return items


def _load_office_items(
    body: bytes,
    content_type: str,
    *,
    max_uncompressed_bytes: int = 200_000_000,
) -> tuple[Literal["docx", "xlsx", "pptx"], dict[str, bytes], list[OfficeItem]]:
    kind = detect_office_kind(body, content_type)
    if kind not in {"docx", "xlsx", "pptx"}:
        raise OfficeExtractionError("unsupported_office_format", "not a supported OOXML document")
    try:
        with ZipFile(BytesIO(body)) as archive:
            members = _safe_members(archive, max_uncompressed_bytes=max_uncompressed_bytes)
    except BadZipFile as error:
        raise OfficeExtractionError("office_archive_invalid", str(error)) from error
    if kind == "docx":
        items = _docx_items(members)
    elif kind == "xlsx":
        items = _xlsx_items(members)
    else:
        items = _pptx_items(members)
    return kind, members, items


def extract_office_blocks(
    body: bytes,
    content_type: str,
    *,
    source_id: str,
    artifact_id: UUID,
    max_items: int = 100_000,
) -> OfficeExtractionResult:
    """Extract OOXML objects while keeping every block anchored to the raw file."""

    kind, members, all_items = _load_office_items(body, content_type)
    truncated = len(all_items) > max_items
    items = all_items[:max_items]
    digest = hashlib.sha256(body).hexdigest()
    blocks: list[ParsedBlock] = []
    for sequence, item in enumerate(items):
        text_hash = sha256_text(item.text)
        locator = OfficeLocator(
            artifact_sha256=digest,
            office_kind=kind,
            part_name=item.part_name,
            item_kind=item.item_kind,
            item_index=item.item_index,
            item_key=item.item_key,
            section_label=item.section_label,
            exact_quote=item.text,
        )
        blocks.append(
            ParsedBlock(
                id=uuid5(NAMESPACE_URL, f"{source_id}|{digest}|{item.part_name}|{item.item_kind}|{item.item_key}|{text_hash}"),
                source_id=source_id,
                artifact_id=artifact_id,
                parser=PARSER_NAME,
                parser_version=PARSER_VERSION,
                block_type=item.block_type,
                text=item.text,
                normalized_text=item.text,
                text_sha256=text_hash,
                sequence=sequence,
                locator=locator,
            )
        )
    return OfficeExtractionResult(kind, tuple(blocks), len(members), len(items), truncated)


def replay_office_locator(body: bytes, locator: OfficeLocator) -> ReplayResult:
    if hashlib.sha256(body).hexdigest() != locator.artifact_sha256:
        return ReplayResult(False, "artifact_sha256_mismatch")
    try:
        kind, _members, items = _load_office_items(body, "application/octet-stream")
    except OfficeExtractionError as error:
        return ReplayResult(False, error.code)
    if kind != locator.office_kind:
        return ReplayResult(False, "office_kind_mismatch")
    matches = [
        item
        for item in items
        if item.part_name == locator.part_name
        and item.item_kind == locator.item_kind
        and item.item_index == locator.item_index
        and item.item_key == locator.item_key
    ]
    if not matches:
        return ReplayResult(False, "office_item_not_found")
    if matches[0].text != locator.exact_quote:
        return ReplayResult(False, "exact_quote_mismatch")
    return ReplayResult(True, None)
