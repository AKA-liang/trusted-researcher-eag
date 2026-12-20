"""Structured metadata and link inventory for acquired web documents."""

from __future__ import annotations

import json
from urllib.parse import urljoin

from lxml import etree, html
from pydantic import BaseModel, ConfigDict, Field

from .language import LanguageProfile, profile_language


class WebLink(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    text: str = ""
    rel: list[str] = Field(default_factory=list)
    kind: str = "page"


class WebDocumentMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    description: str | None = None
    authors: list[str] = Field(default_factory=list)
    published_at: str | None = None
    modified_at: str | None = None
    canonical_url: str | None = None
    declared_languages: list[str] = Field(default_factory=list)
    language: LanguageProfile
    links: list[WebLink] = Field(default_factory=list)
    json_ld_types: list[str] = Field(default_factory=list)


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = " ".join(value.split())
    return normalized or None


def _first(document: etree._Element, expressions: tuple[str, ...]) -> str | None:
    for expression in expressions:
        values = document.xpath(expression)
        for value in values:
            if isinstance(value, etree._Element):
                candidate = _clean(" ".join(value.itertext()))
            else:
                candidate = _clean(str(value))
            if candidate:
                return candidate
    return None


def _values(document: etree._Element, expressions: tuple[str, ...]) -> list[str]:
    values: list[str] = []
    for expression in expressions:
        for value in document.xpath(expression):
            candidate = _clean(
                " ".join(value.itertext()) if isinstance(value, etree._Element) else str(value)
            )
            if candidate and candidate not in values:
                values.append(candidate)
    return values


def _json_ld(document: etree._Element) -> tuple[list[dict[str, object]], list[str]]:
    objects: list[dict[str, object]] = []
    types: list[str] = []
    for value in document.xpath(
        "//script[translate(@type,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')="
        "'application/ld+json']/text()"
    ):
        try:
            loaded = json.loads(str(value))
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        candidates = loaded if isinstance(loaded, list) else [loaded]
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            graph = candidate.get("@graph")
            if isinstance(graph, list):
                candidates.extend(item for item in graph if isinstance(item, dict))
            objects.append(candidate)
            kind = candidate.get("@type")
            for item in kind if isinstance(kind, list) else [kind]:
                if isinstance(item, str) and item not in types:
                    types.append(item)
    return objects, types


def _json_value(objects: list[dict[str, object]], keys: tuple[str, ...]) -> str | None:
    for item in objects:
        for key in keys:
            value = item.get(key)
            if isinstance(value, str) and _clean(value):
                return _clean(value)
            if key == "author" and isinstance(value, dict):
                name = value.get("name")
                if isinstance(name, str) and _clean(name):
                    return _clean(name)
    return None


def extract_web_document_metadata(
    raw_html: bytes | str,
    *,
    base_url: str,
    visible_text: str,
    target_language: str | None = None,
    maximum_links: int = 2_000,
) -> WebDocumentMetadata:
    document = html.fromstring(raw_html)
    json_objects, json_types = _json_ld(document)
    declared_languages = _values(
        document,
        (
            "/html/@lang",
            "//meta[translate(@http-equiv,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')="
            "'content-language']/@content",
        ),
    )
    expanded_languages: list[str] = []
    for declaration in declared_languages:
        expanded_languages.extend(
            item.strip() for item in declaration.replace(";", ",").split(",") if item.strip()
        )
    title = _first(
        document,
        (
            "//meta[@property='og:title']/@content",
            "//meta[@name='twitter:title']/@content",
            "//title/text()",
            "//h1[1]",
        ),
    )
    description = _first(
        document,
        (
            "//meta[@name='description']/@content",
            "//meta[@property='og:description']/@content",
            "//meta[@name='twitter:description']/@content",
        ),
    )
    canonical = _first(
        document,
        (
            "//link[contains(concat(' ', normalize-space(@rel), ' '), ' canonical ')]/@href",
            "//meta[@property='og:url']/@content",
        ),
    )
    canonical_url = urljoin(base_url, canonical) if canonical else None
    authors = _values(
        document,
        (
            "//meta[@name='author']/@content",
            "//meta[@property='article:author']/@content",
            "//*[@rel='author']",
            "//*[contains(concat(' ', normalize-space(@class), ' '), ' author ')]",
        ),
    )
    json_author = _json_value(json_objects, ("author",))
    if json_author and json_author not in authors:
        authors.append(json_author)
    published = _first(
        document,
        (
            "//meta[@property='article:published_time']/@content",
            "//meta[@name='date']/@content",
            "//time[@datetime][1]/@datetime",
        ),
    ) or _json_value(json_objects, ("datePublished", "uploadDate"))
    modified = _first(
        document,
        (
            "//meta[@property='article:modified_time']/@content",
            "//meta[@name='last-modified']/@content",
        ),
    ) or _json_value(json_objects, ("dateModified",))

    links: list[WebLink] = []
    seen: set[tuple[str, str]] = set()
    for element in document.xpath("//a[@href]|//link[@href]"):
        href = _clean(element.get("href"))
        if not href:
            continue
        absolute = urljoin(base_url, href)
        if not absolute.startswith(("http://", "https://")):
            continue
        rel = sorted(
            {
                item.casefold()
                for item in (element.get("rel") or "").split()
                if item.strip()
            }
        )
        text = _clean(" ".join(element.itertext())) or ""
        key = (absolute, " ".join(rel))
        if key in seen:
            continue
        seen.add(key)
        suffix = absolute.split("?", 1)[0].casefold()
        kind = (
            "document"
            if suffix.endswith(
                (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".csv")
            )
            else "feed"
            if suffix.endswith((".rss", ".atom", ".xml"))
            else "page"
        )
        links.append(WebLink(url=absolute, text=text, rel=rel, kind=kind))
        if len(links) >= maximum_links:
            break

    return WebDocumentMetadata(
        title=title,
        description=description,
        authors=authors,
        published_at=published,
        modified_at=modified,
        canonical_url=canonical_url,
        declared_languages=expanded_languages,
        language=profile_language(
            visible_text,
            declared_languages=expanded_languages,
            target_language=target_language,
        ),
        links=links,
        json_ld_types=json_types,
    )
