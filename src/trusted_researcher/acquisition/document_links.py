"""Extract normalized, anchor-aware links from immutable acquired documents."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urljoin, urlsplit

from lxml import html as lxml_html

from .html_blocks import normalize_text
from .urls import normalize_url


_MARKDOWN_LINK = re.compile(r"\[([^\]]*)\]\((https?://[^)\s]+)")
_BARE_URL = re.compile(r"https?://[^\s<>\]\[\)\}]+")
_SCRIPT_URL = re.compile(
    r"(?:window\.open|location(?:\.href)?\s*=)\s*\(?\s*['\"]([^'\"]+)['\"]",
    re.IGNORECASE,
)


def _safe_link(value: str, base_url: str) -> str | None:
    try:
        normalized = normalize_url(urljoin(base_url, value.strip()))
        base = normalize_url(base_url)
    except (TypeError, ValueError):
        return None
    return normalized if normalized != base else None


def _resource_type(url: str) -> str:
    path = urlsplit(url).path.lower()
    if path.endswith(".pdf"):
        return "pdf"
    if path.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg")):
        return "image"
    if path.endswith((".mp4", ".webm", ".mov", ".m4v", ".mp3", ".wav", ".ogg")):
        return "media"
    if path.endswith((
        ".doc", ".docx", ".docm", ".xls", ".xlsx", ".xlsm",
        ".ppt", ".pptx", ".pptm",
    )):
        return "office"
    if path.endswith((".json", ".jsonl", ".xml", ".rss", ".atom")) or "/api/" in path:
        return "structured"
    return "web"


def extract_document_links(
    body: bytes,
    content_type: str,
    base_url: str,
    *,
    limit: int = 500,
) -> dict[str, Any]:
    """Return canonical and outbound links without treating link text as evidence."""

    canonical_url: str | None = None
    rows: dict[str, dict[str, Any]] = {}
    if "html" in content_type:
        try:
            document = lxml_html.fromstring(body, base_url=base_url)
            canonical_values = document.xpath(
                "//link[contains(concat(' ', normalize-space(@rel), ' '), ' canonical ')]/@href"
            )
            for value in canonical_values:
                canonical_url = _safe_link(value, base_url)
                if canonical_url:
                    break
            for element in document.xpath("//link[@href]"):
                rel_values = sorted(
                    {item for item in element.get("rel", "").lower().split() if item}
                )
                mime_type = element.get("type", "").lower()
                if not (
                    set(rel_values) & {"alternate", "sitemap"}
                    or mime_type
                    in {
                        "application/rss+xml",
                        "application/atom+xml",
                        "application/json",
                    }
                ):
                    continue
                target = _safe_link(element.get("href", ""), base_url)
                if not target:
                    continue
                label = element.get("title", "") or element.get("hreflang", "") or mime_type
                rows[target] = {
                    "url": target,
                    "anchor_text": normalize_text(label)[:500],
                    "rel": rel_values,
                    "resource_type": _resource_type(target),
                }
            for element in document.xpath("//a[@href]"):
                target = _safe_link(element.get("href", ""), base_url)
                if not target:
                    continue
                anchor = normalize_text(" ".join(element.itertext()))
                rel = sorted({item for item in element.get("rel", "").lower().split() if item})
                existing = rows.get(target)
                row = {
                    "url": target,
                    "anchor_text": anchor[:500],
                    "rel": rel,
                    "resource_type": _resource_type(target),
                }
                if existing is None or (not existing["anchor_text"] and anchor):
                    rows[target] = row
            for element in document.xpath("//*[@data-href or @data-url or @data-download or @onclick]"):
                raw_values = [
                    element.get("data-href", ""),
                    element.get("data-url", ""),
                    element.get("data-download", ""),
                ]
                onclick = element.get("onclick", "")
                raw_values.extend(_SCRIPT_URL.findall(onclick))
                anchor = normalize_text(" ".join(element.itertext()))
                for value in raw_values:
                    if not value:
                        continue
                    target = _safe_link(value, base_url)
                    if not target:
                        continue
                    existing = rows.get(target)
                    row = {
                        "url": target,
                        "anchor_text": anchor[:500],
                        "rel": ["script-discovered"],
                        "resource_type": _resource_type(target),
                    }
                    if existing is None or (not existing["anchor_text"] and anchor):
                        rows[target] = row
        except (TypeError, ValueError):
            pass
    elif content_type.startswith("text/"):
        text = body.decode("utf-8-sig", errors="replace")
        linked_urls: set[str] = set()
        for label, value in _MARKDOWN_LINK.findall(text):
            target = _safe_link(value, base_url)
            if not target:
                continue
            linked_urls.add(target)
            rows[target] = {
                "url": target,
                "anchor_text": normalize_text(label)[:500],
                "rel": [],
                "resource_type": _resource_type(target),
            }
        for value in _BARE_URL.findall(text):
            target = _safe_link(value, base_url)
            if target and target not in linked_urls:
                rows[target] = {
                    "url": target,
                    "anchor_text": "",
                    "rel": [],
                    "resource_type": _resource_type(target),
                }
    links = sorted(rows.values(), key=lambda item: item["url"])[:limit]
    return {
        "canonical_url": canonical_url,
        "outbound_urls": [item["url"] for item in links],
        "links": links,
        "link_text_is_evidence": False,
    }
