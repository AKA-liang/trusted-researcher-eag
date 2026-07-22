"""Deterministic normalization for public JSON, RSS/Atom, sitemap, and XML documents."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from lxml import etree, html as lxml_html


@dataclass(frozen=True, slots=True)
class StructuredDocument:
    kind: str
    markdown: bytes
    item_count: int
    discovery_only: bool
    truncated: bool = False


def _clean_markup(value: str) -> str:
    value = value.strip()
    if not value:
        return ""
    try:
        root = lxml_html.fromstring(f"<div>{value}</div>")
        return " ".join(" ".join(root.itertext()).split())
    except (TypeError, ValueError):
        return " ".join(value.split())


def _json_lines(value: Any, *, max_items: int) -> tuple[list[str], int, bool]:
    lines: list[str] = ["# Structured JSON response"]
    seen = 0
    truncated = False

    def visit(item: Any, path: str, depth: int) -> None:
        nonlocal seen, truncated
        if seen >= max_items:
            truncated = True
            return
        if depth > 12:
            lines.append(f"- {path}: [maximum depth reached]")
            seen += 1
            return
        if isinstance(item, dict):
            for key in sorted(item, key=lambda entry: str(entry)):
                visit(item[key], f"{path}.{key}" if path else str(key), depth + 1)
        elif isinstance(item, list):
            for index, child in enumerate(item):
                visit(child, f"{path}[{index}]", depth + 1)
        else:
            rendered = json.dumps(item, ensure_ascii=False) if item is not None else "null"
            lines.append(f"- {path or 'value'}: {rendered}")
            seen += 1

    visit(value, "", 0)
    return lines, seen, truncated


def _local_name(element: etree._Element) -> str:
    return etree.QName(element.tag).localname.casefold() if isinstance(element.tag, str) else ""


def _child_text(element: etree._Element, name: str) -> str:
    for child in element.iterchildren():
        if _local_name(child) == name.casefold():
            return " ".join("".join(child.itertext()).split())
    return ""


def _xml_document(body: bytes, *, max_items: int) -> StructuredDocument:
    parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=True, huge_tree=False)
    root = etree.fromstring(body, parser=parser)
    root_name = _local_name(root)
    if root_name in {"urlset", "sitemapindex"}:
        locations = [
            " ".join("".join(element.itertext()).split())
            for element in root.iter()
            if _local_name(element) == "loc"
        ]
        truncated = len(locations) > max_items
        locations = locations[:max_items]
        lines = ["# Sitemap", *[f"- [{url}]({url})" for url in locations if url]]
        return StructuredDocument(
            kind="sitemap",
            markdown=("\n".join(lines) + "\n").encode("utf-8"),
            item_count=len(locations),
            discovery_only=True,
            truncated=truncated,
        )
    entries = [element for element in root.iter() if _local_name(element) in {"item", "entry"}]
    if root_name in {"rss", "feed"} or entries:
        truncated = len(entries) > max_items
        lines = ["# Public feed"]
        for entry in entries[:max_items]:
            title = _child_text(entry, "title") or "Untitled entry"
            link = _child_text(entry, "link")
            if not link:
                for child in entry.iterchildren():
                    if _local_name(child) == "link" and child.get("href"):
                        link = child.get("href", "")
                        break
            published = (
                _child_text(entry, "published")
                or _child_text(entry, "updated")
                or _child_text(entry, "pubdate")
            )
            description = _clean_markup(
                _child_text(entry, "description")
                or _child_text(entry, "summary")
            )
            lines.append(f"## [{title}]({link})" if link else f"## {title}")
            if published:
                lines.append(f"- Published: {published}")
            if description:
                lines.append(description[:2000])
        return StructuredDocument(
            kind="feed",
            markdown=("\n\n".join(lines) + "\n").encode("utf-8"),
            item_count=min(len(entries), max_items),
            discovery_only=True,
            truncated=truncated,
        )
    lines = ["# Structured XML response"]
    count = 0
    truncated = False
    for element in root.iter():
        if count >= max_items:
            truncated = True
            break
        if len(element) or not (element.text or "").strip():
            continue
        value = " ".join((element.text or "").split())
        lines.append(f"- {_local_name(element)}: {value}")
        count += 1
    return StructuredDocument(
        kind="xml",
        markdown=("\n".join(lines) + "\n").encode("utf-8"),
        item_count=count,
        discovery_only=False,
        truncated=truncated,
    )


def normalize_structured_document(
    body: bytes,
    content_type: str,
    *,
    max_items: int = 10_000,
) -> StructuredDocument:
    normalized_type = content_type.split(";", 1)[0].strip().casefold()
    if normalized_type == "application/json" or normalized_type.endswith("+json"):
        value = json.loads(body.decode("utf-8-sig", errors="strict"))
        lines, count, truncated = _json_lines(value, max_items=max_items)
        return StructuredDocument(
            kind="json",
            markdown=("\n".join(lines) + "\n").encode("utf-8"),
            item_count=count,
            discovery_only=False,
            truncated=truncated,
        )
    if normalized_type in {
        "application/xml",
        "text/xml",
        "application/rss+xml",
        "application/atom+xml",
    } or body.lstrip().startswith(b"<"):
        return _xml_document(body, max_items=max_items)
    raise ValueError(f"unsupported structured content type: {content_type}")

