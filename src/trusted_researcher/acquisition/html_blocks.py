"""HTML parsing that preserves deterministic DOM evidence locators."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from uuid import NAMESPACE_URL, UUID, uuid5

from lxml import etree, html

from .contracts import BlockType, HTMLLocator, ParsedBlock


PARSER_NAME = "eag-lxml-blocks"
PARSER_VERSION = "0.1.0"
_WHITESPACE = re.compile(r"\s+")
_BLOCK_XPATH = (
    ".//*[self::h1 or self::h2 or self::h3 or self::h4 or self::h5 or self::h6 "
    "or self::p or self::li or self::blockquote or self::pre or self::figcaption or self::tr]"
)
_REMOVE_XPATH = "//script|//style|//noscript|//template|//svg|//canvas"


def normalize_text(value: str) -> str:
    return _WHITESPACE.sub(" ", value).strip()


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def sha256_text(value: str) -> str:
    return sha256_bytes(value.encode("utf-8"))


def _is_hidden(element: etree._Element) -> bool:
    for node in (element, *element.iterancestors()):
        if node.get("hidden") is not None or node.get("aria-hidden", "").lower() == "true":
            return True
        style = node.get("style", "").replace(" ", "").lower()
        if "display:none" in style or "visibility:hidden" in style:
            return True
    return False


def _block_type(tag: str) -> BlockType:
    if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
        return BlockType.HEADING
    if tag == "p":
        return BlockType.PARAGRAPH
    if tag == "li":
        return BlockType.LIST_ITEM
    if tag == "blockquote":
        return BlockType.QUOTE
    if tag == "pre":
        return BlockType.CODE
    if tag == "tr":
        return BlockType.TABLE_ROW
    if tag == "figcaption":
        return BlockType.CAPTION
    return BlockType.OTHER


def _content_root(document: etree._Element) -> etree._Element:
    candidates = document.xpath(
        "//article|//main|//*[@role='main']|"
        "//section[contains(translate(@class,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'article')]|"
        "//div[contains(translate(@class,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'article')]|"
        "//div[contains(translate(@class,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'content')]|"
        "//div[contains(translate(@id,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'article')]|"
        "//div[contains(translate(@id,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'content')]"
    )

    def score(item: etree._Element) -> float:
        text = normalize_text(" ".join(item.itertext()))
        if len(text) < 80:
            return -1
        link_text = normalize_text(
            " ".join(
                child_text
                for link in item.xpath(".//a")
                for child_text in link.itertext()
            )
        )
        paragraphs = len(item.xpath(".//p"))
        headings = len(item.xpath(".//*[self::h1 or self::h2 or self::h3]"))
        label = " ".join(
            (item.get("id", ""), item.get("class", ""), item.get("role", ""))
        ).casefold()
        positive = 500 if any(
            marker in label
            for marker in ("article", "content", "main", "post", "story", "entry")
        ) else 0
        negative = 900 if any(
            marker in label
            for marker in ("nav", "menu", "footer", "sidebar", "comment", "related")
        ) else 0
        return len(text) + paragraphs * 90 + headings * 40 + positive - len(link_text) * 1.5 - negative

    scored = [(score(item), item) for item in candidates]
    viable = [entry for entry in scored if entry[0] > 0]
    if viable:
        return max(viable, key=lambda entry: entry[0])[1]
    bodies = document.xpath("//body")
    return bodies[0] if bodies else document


def _context(text: str, limit: int = 48) -> tuple[str, str]:
    if len(text) <= limit * 2:
        return "", ""
    return text[:limit], text[-limit:]


def parse_html_blocks(
    raw_html: bytes | str,
    *,
    source_id: str,
    artifact_id: UUID,
    minimum_text_length: int = 2,
) -> list[ParsedBlock]:
    raw_bytes = raw_html.encode("utf-8") if isinstance(raw_html, str) else raw_html
    artifact_sha256 = sha256_bytes(raw_bytes)
    document = html.fromstring(raw_bytes)
    for removable in document.xpath(_REMOVE_XPATH):
        parent = removable.getparent()
        if parent is not None:
            parent.remove(removable)

    tree = document.getroottree()
    root = _content_root(document)
    blocks: list[ParsedBlock] = []
    previous_signature: tuple[str, str] | None = None

    for element in root.xpath(_BLOCK_XPATH):
        if _is_hidden(element):
            continue
        tag = str(element.tag).lower()
        if tag == "p" and any(str(parent.tag).lower() in {"li", "blockquote"} for parent in element.iterancestors()):
            continue
        text = normalize_text(" ".join(element.itertext()))
        if len(text) < minimum_text_length:
            continue
        xpath = tree.getpath(element)
        signature = (xpath, text)
        if signature == previous_signature:
            continue
        previous_signature = signature
        text_hash = sha256_text(text)
        prefix, suffix = _context(text)
        sequence = len(blocks)
        block_id = uuid5(NAMESPACE_URL, f"{source_id}|{artifact_sha256}|{xpath}|{text_hash}")
        blocks.append(
            ParsedBlock(
                id=block_id,
                source_id=source_id,
                artifact_id=artifact_id,
                parser=PARSER_NAME,
                parser_version=PARSER_VERSION,
                block_type=_block_type(tag),
                text=text,
                normalized_text=text,
                text_sha256=text_hash,
                sequence=sequence,
                locator=HTMLLocator(
                    artifact_sha256=artifact_sha256,
                    xpath=xpath,
                    tag=tag,
                    text_start=0,
                    text_end=len(text),
                    exact_quote=text,
                    prefix=prefix,
                    suffix=suffix,
                ),
            )
        )
    return blocks


@dataclass(frozen=True, slots=True)
class ReplayResult:
    matched: bool
    reason: str
    actual_text: str | None = None


def replay_html_locator(raw_html: bytes | str, locator: HTMLLocator) -> ReplayResult:
    raw_bytes = raw_html.encode("utf-8") if isinstance(raw_html, str) else raw_html
    if sha256_bytes(raw_bytes) != locator.artifact_sha256:
        return ReplayResult(False, "artifact_hash_mismatch")
    document = html.fromstring(raw_bytes)
    for removable in document.xpath(_REMOVE_XPATH):
        parent = removable.getparent()
        if parent is not None:
            parent.remove(removable)
    matches = document.xpath(locator.xpath)
    if len(matches) != 1:
        return ReplayResult(False, "xpath_not_unique")
    actual_text = normalize_text(" ".join(matches[0].itertext()))
    if actual_text != locator.exact_quote:
        return ReplayResult(False, "quote_mismatch", actual_text)
    if str(matches[0].tag).lower() != locator.tag:
        return ReplayResult(False, "tag_mismatch", actual_text)
    return ReplayResult(True, "matched", actual_text)
