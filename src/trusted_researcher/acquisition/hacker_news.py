"""Bounded Hacker News item/thread connector using the public Firebase API."""

from __future__ import annotations

import asyncio
import html as html_stdlib
import json
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

import httpx
from lxml import html

from .http_fetcher import FetchFailure, RobotsCheck, SafeHTTPFetcher
from .security import HostResolver


CONNECTOR_NAME = "hacker-news-firebase"
CONNECTOR_VERSION = "0.1.0"
API_DOMAIN = "hacker-news.firebaseio.com"
_WHITESPACE = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class HackerNewsThread:
    item_id: int
    source_url: str
    api_root_url: str
    raw_json: bytes
    markdown: bytes
    item_count: int
    comment_count: int
    failed_item_ids: tuple[int, ...]
    truncated: bool
    robots: RobotsCheck


def hacker_news_item_id(url: str) -> int | None:
    parts = urlsplit(url)
    if parts.hostname != "news.ycombinator.com" or parts.path.rstrip("/") != "/item":
        return None
    values = parse_qs(parts.query).get("id", [])
    if len(values) != 1 or not values[0].isdigit():
        return None
    return int(values[0])


def _plain_text(value: str) -> str:
    if not value:
        return ""
    try:
        text = html.fromstring(f"<div>{value}</div>").text_content()
    except (TypeError, ValueError):
        text = value
    return _WHITESPACE.sub(" ", html_stdlib.unescape(text)).strip()


def _item_url(item_id: int) -> str:
    return f"https://{API_DOMAIN}/v0/item/{item_id}.json"


async def fetch_hacker_news_thread(
    page_url: str,
    *,
    client: httpx.AsyncClient,
    resolver: HostResolver,
    max_items: int = 60,
    max_depth: int = 4,
    concurrency: int = 8,
) -> HackerNewsThread:
    root_id = hacker_news_item_id(page_url)
    if root_id is None:
        raise ValueError("URL is not a Hacker News item")
    fetcher = SafeHTTPFetcher(
        client,
        allowed_domains={API_DOMAIN},
        max_bytes=2_000_000,
        max_transient_retries=3,
        resolver=resolver,
    )
    pending: list[tuple[int, int]] = [(root_id, 0)]
    queued = {root_id}
    items: dict[int, dict] = {}
    failures: list[int] = []
    first_robots: RobotsCheck | None = None
    semaphore = asyncio.Semaphore(concurrency)

    async def get_item(item_id: int) -> tuple[int, dict | None, RobotsCheck | None]:
        async with semaphore:
            try:
                page = await fetcher.fetch(_item_url(item_id))
                value = json.loads(page.body)
            except (FetchFailure, httpx.HTTPError, json.JSONDecodeError, TypeError, ValueError):
                return item_id, None, None
            return item_id, value if isinstance(value, dict) else None, page.robots

    while pending and len(items) + len(failures) < max_items:
        batch = pending[:concurrency]
        del pending[:concurrency]
        results = await asyncio.gather(*(get_item(item_id) for item_id, _ in batch))
        depths = {item_id: depth for item_id, depth in batch}
        for item_id, value, robots in results:
            if first_robots is None and robots is not None:
                first_robots = robots
            if value is None:
                failures.append(item_id)
                continue
            items[item_id] = value
            depth = depths[item_id]
            if depth >= max_depth:
                continue
            for child in value.get("kids", []) if isinstance(value.get("kids"), list) else []:
                if isinstance(child, int) and child not in queued and len(queued) < max_items:
                    queued.add(child)
                    pending.append((child, depth + 1))
    if root_id not in items:
        raise FetchFailure("hn_api_failed", "Hacker News API did not return the root item")
    ordered = [items[root_id], *(items[item_id] for item_id in sorted(items) if item_id != root_id)]
    lines = [f"# Hacker News item {root_id}", ""]
    for index, item in enumerate(ordered):
        item_id = int(item.get("id", root_id))
        item_type = str(item.get("type") or "item")
        author = str(item.get("by") or "unknown")
        title = _plain_text(str(item.get("title") or ""))
        text = _plain_text(str(item.get("text") or ""))
        if index == 0 and title:
            lines.extend([f"## {title}", ""])
        elif index > 0:
            lines.extend([f"## Comment {item_id}", ""])
        lines.extend(
            [
                f"- item_id: {item_id}",
                f"- type: {item_type}",
                f"- author: {author}",
                f"- hn_url: https://news.ycombinator.com/item?id={item_id}",
            ]
        )
        if item.get("url"):
            lines.append(f"- linked_url: {item['url']}")
        if text:
            lines.extend(["", text])
        lines.append("")
    raw_value = {
        "connector": CONNECTOR_NAME,
        "connector_version": CONNECTOR_VERSION,
        "source_url": page_url,
        "api_root_url": _item_url(root_id),
        "items": ordered,
        "failed_item_ids": failures,
        "truncated": bool(pending),
    }
    if first_robots is None:
        raise FetchFailure("hn_api_failed", "Hacker News API returned no robots decision")
    return HackerNewsThread(
        item_id=root_id,
        source_url=page_url,
        api_root_url=_item_url(root_id),
        raw_json=(json.dumps(raw_value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        markdown=("\n".join(lines).rstrip() + "\n").encode("utf-8"),
        item_count=len(ordered),
        comment_count=sum(item.get("type") == "comment" for item in ordered),
        failed_item_ids=tuple(failures),
        truncated=bool(pending),
        robots=first_robots,
    )
