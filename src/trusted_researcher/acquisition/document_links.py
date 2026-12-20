"""Extract normalized, anchor-aware links from immutable acquired documents."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

from lxml import html as lxml_html

from .dart import extract_dart_replay_links
from .html_blocks import normalize_text
from .urls import normalize_url


_MARKDOWN_LINK = re.compile(r"\[([^\]]*)\]\((https?://[^)\s]+)")
_BARE_URL = re.compile(r"https?://[^\s<>\]\[\)\}]+")
_SCRIPT_URL = re.compile(
    r"(?:window\.open|location(?:\.href)?\s*=)\s*\(?\s*['\"]([^'\"]+)['\"]",
    re.IGNORECASE,
)
_KRX_DISCLOSURE_VIEWER = re.compile(
    r"openDisclsViewer\(\s*['\"]([0-9]{10,20})['\"]\s*,\s*['\"]([^'\"]*)['\"]\s*\)",
    re.IGNORECASE,
)
_KRX_DOCUMENT_NUMBER = re.compile(r"^([0-9]{10,20})\|[A-Z]$", re.IGNORECASE)
_KRX_SET_PATH = re.compile(
    r"parent\.setPath\(\s*['\"]([^'\"]*)['\"]\s*,\s*['\"]([^'\"]+)['\"]",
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
    if path.endswith(
        (
            ".doc",
            ".docx",
            ".docm",
            ".xls",
            ".xlsx",
            ".xlsm",
            ".ppt",
            ".pptx",
            ".pptm",
        )
    ):
        return "office"
    if path.endswith((".json", ".jsonl", ".xml", ".rss", ".atom")) or "/api/" in path:
        return "structured"
    return "web"


def _put_script_discovered_link(
    rows: dict[str, dict[str, Any]],
    *,
    value: str,
    base_url: str,
    label: str,
) -> None:
    target = _safe_link(value, base_url)
    if not target:
        return
    existing = rows.get(target)
    row = {
        "url": target,
        "anchor_text": normalize_text(label)[:500],
        "rel": ["script-discovered"],
        "resource_type": _resource_type(target),
    }
    if existing is None or (not existing["anchor_text"] and label):
        rows[target] = row


def _extract_krx_replay_links(
    document: Any,
    body: bytes,
    base_url: str,
    rows: dict[str, dict[str, Any]],
) -> None:
    """Materialize KIND's JavaScript-only disclosure chain as replayable GETs.

    KIND search results open a viewer with an acceptance number.  The viewer
    then submits its selected document number to ``searchContents``, whose
    response calls ``parent.setPath`` with the actual filing HTML.  None of
    those hops are ordinary anchors, so generic link extraction cannot follow
    the official original without this adapter.
    """

    parsed_base = urlsplit(base_url)
    if parsed_base.hostname not in {"kind.krx.co.kr", "global.krx.co.kr"}:
        return

    for option in document.xpath("//select[@id='mainDoc']/option[@value]"):
        match = _KRX_DOCUMENT_NUMBER.fullmatch(option.get("value", "").strip())
        if not match:
            continue
        query = urlencode({"method": "searchContents", "docNo": match.group(1)})
        label = normalize_text(" ".join(option.itertext())) or "KRX disclosure contents"
        _put_script_discovered_link(
            rows,
            value=f"/common/disclsviewer.do?{query}",
            base_url=base_url,
            label=label,
        )

    text = body.decode("utf-8", errors="replace")
    for toc_path, document_path in _KRX_SET_PATH.findall(text):
        if toc_path:
            _put_script_discovered_link(
                rows,
                value=toc_path,
                base_url=base_url,
                label="KRX disclosure table of contents",
            )
        _put_script_discovered_link(
            rows,
            value=document_path,
            base_url=base_url,
            label="KRX official disclosure document",
        )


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
                label = (
                    element.get("title", "") or element.get("hreflang", "") or mime_type
                )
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
                rel = sorted(
                    {item for item in element.get("rel", "").lower().split() if item}
                )
                existing = rows.get(target)
                row = {
                    "url": target,
                    "anchor_text": anchor[:500],
                    "rel": rel,
                    "resource_type": _resource_type(target),
                }
                if existing is None or (not existing["anchor_text"] and anchor):
                    rows[target] = row
            for element in document.xpath(
                "//*[@data-href or @data-url or @data-download or @onclick]"
            ):
                raw_values = [
                    element.get("data-href", ""),
                    element.get("data-url", ""),
                    element.get("data-download", ""),
                ]
                onclick = element.get("onclick", "")
                raw_values.extend(_SCRIPT_URL.findall(onclick))
                for (
                    acceptance_number,
                    document_number,
                ) in _KRX_DISCLOSURE_VIEWER.findall(onclick):
                    row_elements = element.xpath("ancestor::tr[1]")
                    row_label = normalize_text(
                        " ".join(row_elements[0].itertext())
                        if row_elements
                        else " ".join(element.itertext())
                    )
                    _put_script_discovered_link(
                        rows,
                        value=(
                            "/common/disclsviewer.do?method=searchInitInfo"
                            f"&acptNo={acceptance_number}&docNo={document_number}"
                        ),
                        base_url=base_url,
                        label=row_label,
                    )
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
            _extract_krx_replay_links(document, body, base_url, rows)
            dart_links = extract_dart_replay_links(body, content_type, base_url)
            # The Korean filing viewer is explicitly disallowed by DART's
            # robots.txt.  The same official filing is available through the
            # FSS English viewer, whose robots endpoint has no disallow rule.
            # Avoid spending a navigation slot on the predictably blocked
            # Korean sibling when the adapter emitted its official mirror.
            for dart_link in dart_links:
                if (
                    dart_link.relation == "official-filing"
                    and "englishdart.fss.or.kr/dsbh001/main.do" in dart_link.url
                ):
                    filing_number = dict(
                        parse_qsl(urlsplit(dart_link.url).query)
                    ).get("rcpNo")
                    if filing_number:
                        blocked_sibling = _safe_link(
                            "https://dart.fss.or.kr/dsaf001/main.do?"
                            + urlencode({"rcpNo": filing_number}),
                            base_url,
                        )
                        if blocked_sibling:
                            rows.pop(blocked_sibling, None)
            for dart_link in dart_links:
                target = _safe_link(dart_link.url, base_url)
                if not target:
                    continue
                rows[target] = {
                    "url": target,
                    "anchor_text": dart_link.label,
                    "rel": [dart_link.relation],
                    "resource_type": dart_link.resource_type,
                }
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
