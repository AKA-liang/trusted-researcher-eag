"""Discover deterministic alternate representations of public web pages."""

from __future__ import annotations

from pathlib import PurePosixPath
from urllib.parse import urlsplit, urlunsplit

from .urls import normalize_url


LOCALE_SEGMENTS = {
    "cn",
    "de",
    "en",
    "es",
    "fr",
    "ja",
    "ko",
    "pt",
    "zh-cn",
    "zh-hans",
    "zh-hant",
    "zh-tw",
}


def alternate_representation_urls(url: str) -> tuple[str, ...]:
    """Return conservative same-origin candidates such as official Markdown docs."""

    normalized = normalize_url(url)
    parts = urlsplit(normalized)
    path = parts.path.rstrip("/") or "/"
    suffix = PurePosixPath(path).suffix.lower()
    segments = {segment.lower() for segment in PurePosixPath(path).parts}
    candidates: list[str] = []
    path_parts = [part for part in PurePosixPath(path).parts if part != "/"]
    if path_parts and path_parts[0].casefold() in LOCALE_SEGMENTS:
        canonical_path = "/" + "/".join(path_parts[1:])
        candidates.append(urlunsplit((parts.scheme, parts.netloc, canonical_path or "/", parts.query, "")))
    if not suffix and segments.intersection({"docs", "help"}):
        candidates.append(urlunsplit((parts.scheme, parts.netloc, f"{path}.md", parts.query, "")))
    return tuple(dict.fromkeys(candidates))
