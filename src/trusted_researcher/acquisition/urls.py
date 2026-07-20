"""Conservative URL normalization for identity and duplicate detection."""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


TRACKING_PARAMETERS = frozenset(
    {
        "fbclid",
        "gclid",
        "dclid",
        "msclkid",
        "mc_cid",
        "mc_eid",
        "igshid",
        "yclid",
        "_hsenc",
        "_hsmi",
    }
)

_PERCENT_ESCAPE = re.compile(r"%[0-9a-fA-F]{2}")


def _uppercase_percent_escape(match: re.Match[str]) -> str:
    return match.group(0).upper()


def normalize_url(url: str) -> str:
    """Normalize a URL without assuming that different paths are equivalent."""

    raw = url.strip()
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError("only http and https URLs can be normalized")
    if not parts.hostname:
        raise ValueError("URL must include a hostname")
    if parts.username is not None or parts.password is not None:
        raise ValueError("URLs containing credentials are not accepted")

    host = parts.hostname.rstrip(".").encode("idna").decode("ascii").lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"

    port = parts.port
    if port is not None and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{host}:{port}"
    else:
        netloc = host

    query_items = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        lowered = key.lower()
        if lowered.startswith("utm_") or lowered in TRACKING_PARAMETERS:
            continue
        query_items.append((key, value))
    query_items.sort(key=lambda item: (item[0], item[1]))

    path = _PERCENT_ESCAPE.sub(_uppercase_percent_escape, parts.path or "/")
    return urlunsplit((scheme, netloc, path, urlencode(query_items, doseq=True), ""))

