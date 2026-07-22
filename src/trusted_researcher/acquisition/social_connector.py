"""Public, non-session social/community representation routing."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .urls import normalize_url


@dataclass(frozen=True, slots=True)
class SocialRoute:
    url: str
    kind: str


def public_social_route(url: str) -> SocialRoute | None:
    """Prefer public structured representations when the platform exposes one."""

    normalized = normalize_url(url)
    parts = urlsplit(normalized)
    host = (parts.hostname or "").casefold()
    if host in {"reddit.com", "www.reddit.com", "old.reddit.com"}:
        segments = [segment for segment in parts.path.split("/") if segment]
        if "comments" in segments and not parts.path.casefold().endswith(".json"):
            path = parts.path.rstrip("/") + ".json"
            query = dict(parse_qsl(parts.query, keep_blank_values=True))
            query.update({"raw_json": "1", "limit": "500"})
            return SocialRoute(
                url=urlunsplit(("https", "www.reddit.com", path, urlencode(query), "")),
                kind="reddit_public_thread_json",
            )
    if host == "mp.weixin.qq.com" and parts.path.rstrip("/") == "/s":
        return SocialRoute(url=normalized, kind="wechat_public_account_article")
    if host in {"x.com", "www.x.com", "twitter.com", "www.twitter.com"} and "/status/" in parts.path:
        return SocialRoute(url=normalized, kind="x_public_post_browser_or_api")
    if host == "bsky.app" and "/post/" in parts.path:
        return SocialRoute(url=normalized, kind="bluesky_public_post")
    return None
