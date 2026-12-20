"""Replayable HKEXnews issuer and announcement search.

HKEXnews' public title-search page is a JavaScript client for two same-origin
GET endpoints.  This connector calls those endpoints directly so research runs
can preserve the exact issuer lookup, date windows, progressive result loading,
and final document URLs without depending on fragile form selectors.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import html
import json
import re
from typing import Any, Protocol
from urllib.parse import urlencode, urljoin


HKEX_ORIGIN = "https://www1.hkexnews.hk"
HKEX_TITLE_SEARCH = f"{HKEX_ORIGIN}/search/titlesearch.xhtml?lang=en"
HKEX_SECURITY_LOOKUP = f"{HKEX_ORIGIN}/search/partial.do"
HKEX_ANNOUNCEMENT_SEARCH = f"{HKEX_ORIGIN}/search/titleSearchServlet.do"
_JSONP = re.compile(r"^[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*\((.*)\);?\s*$", re.DOTALL)


class HKEXConnectorError(RuntimeError):
    """Base class for official HKEX connector failures."""


class HKEXSecurityNotFound(HKEXConnectorError):
    """No current or delisted security matched the supplied code/name."""


class HKEXResultLimitError(HKEXConnectorError):
    """One calendar day still exceeds HKEXnews' 1,000-row display cap."""


class _FetchedPage(Protocol):
    body: bytes


class HKEXPageFetcher(Protocol):
    async def fetch(
        self,
        url: str,
        *,
        request_headers: dict[str, str] | None = None,
    ) -> _FetchedPage: ...


@dataclass(frozen=True, slots=True)
class HKEXSecurity:
    stock_id: int
    code: str
    name: str
    status: str


@dataclass(frozen=True, slots=True)
class HKEXAnnouncement:
    news_id: str
    released_at: str
    stock_code: str
    stock_name: str
    title: str
    category: str
    file_type: str
    file_info: str
    document_url: str
    display_document_url: str | None


@dataclass(frozen=True, slots=True)
class HKEXSearchResult:
    security: HKEXSecurity
    announcements: tuple[HKEXAnnouncement, ...]
    date_windows: tuple[tuple[date, date], ...]
    endpoint_requests: tuple[str, ...]


def _decode_jsonp(body: bytes) -> dict[str, Any]:
    text = body.decode("utf-8-sig", errors="strict").strip()
    match = _JSONP.fullmatch(text)
    if match is None:
        raise HKEXConnectorError("HKEX security lookup did not return valid JSONP")
    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError as error:
        raise HKEXConnectorError("HKEX security lookup returned malformed JSON") from error
    if not isinstance(payload, dict):
        raise HKEXConnectorError("HKEX security lookup returned a non-object payload")
    return payload


def _decode_search_payload(body: bytes) -> tuple[list[dict[str, Any]], bool, int, int]:
    try:
        payload = json.loads(body.decode("utf-8-sig", errors="strict"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise HKEXConnectorError("HKEX announcement search returned malformed JSON") from error
    if not isinstance(payload, dict):
        raise HKEXConnectorError("HKEX announcement search returned a non-object payload")
    rows = payload.get("result", [])
    if isinstance(rows, str):
        try:
            rows = json.loads(rows)
        except json.JSONDecodeError as error:
            raise HKEXConnectorError("HKEX announcement result field is malformed") from error
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise HKEXConnectorError("HKEX announcement result field is not an object list")
    try:
        loaded = int(payload.get("loadedRecord", len(rows)))
        total = int(payload.get("recordCnt", len(rows)))
    except (TypeError, ValueError) as error:
        raise HKEXConnectorError("HKEX announcement counts are malformed") from error
    raw_has_next = payload.get("hasNextRow", False)
    has_next = raw_has_next is True or (
        isinstance(raw_has_next, str) and raw_has_next.casefold() in {"1", "true"}
    )
    return rows, has_next, loaded, total


def _normalized_code(value: str) -> str:
    stripped = value.strip()
    return stripped.lstrip("0") or "0" if stripped.isdigit() else stripped.casefold()


def _security_from_row(row: dict[str, Any], *, status: str) -> HKEXSecurity | None:
    try:
        stock_id = int(row["stockId"])
        code = str(row["code"]).strip()
        name = str(row["name"]).strip()
    except (KeyError, TypeError, ValueError):
        return None
    if not code or not name:
        return None
    return HKEXSecurity(stock_id=stock_id, code=code, name=name, status=status)


def _select_security(
    rows: list[dict[str, Any]], identifier: str, *, status: str
) -> HKEXSecurity | None:
    securities = [
        security
        for row in rows
        if (security := _security_from_row(row, status=status)) is not None
    ]
    normalized = _normalized_code(identifier)
    exact_codes = [
        security for security in securities if _normalized_code(security.code) == normalized
    ]
    if exact_codes:
        return exact_codes[0]
    exact_names = [
        security for security in securities if security.name.casefold() == identifier.casefold()
    ]
    if exact_names:
        return exact_names[0]
    return securities[0] if len(securities) == 1 else None


def build_hkex_security_lookup_url(identifier: str, *, status: str) -> str:
    security_type = {"current": "A", "delisted": "I"}.get(status)
    if security_type is None:
        raise ValueError("status must be 'current' or 'delisted'")
    query = identifier.strip()
    if not query or len(query) > 30:
        raise ValueError("identifier must contain 1 to 30 characters")
    return f"{HKEX_SECURITY_LOOKUP}?{urlencode({
        'lang': 'EN',
        'type': security_type,
        'name': query,
        'market': 'SEHK',
        'callback': 'callback',
    })}"


def build_hkex_announcement_search_url(
    security: HKEXSecurity,
    *,
    start_date: date,
    end_date: date,
    title: str = "",
    row_range: int = 100,
) -> str:
    if start_date > end_date:
        raise ValueError("start_date must not be after end_date")
    if not 1 <= row_range <= 1000:
        raise ValueError("row_range must be between 1 and 1000")
    if len(title) > 30:
        raise ValueError("HKEXnews limits title keywords to 30 characters")
    query = urlencode(
        {
            "sortDir": "1",
            "sortByOptions": "DateTime",
            "category": "0" if security.status == "current" else "1",
            "market": "SEHK",
            "stockId": str(security.stock_id),
            "documentType": "-1",
            "fromDate": start_date.strftime("%Y%m%d"),
            "toDate": end_date.strftime("%Y%m%d"),
            "title": title,
            "searchType": "0",
            "t1code": "-2",
            "t2Gcode": "-2",
            "t2code": "-2",
            "rowRange": str(row_range),
            "lang": "E",
        }
    )
    return f"{HKEX_ANNOUNCEMENT_SEARCH}?{query}"


async def resolve_hkex_security(
    fetcher: HKEXPageFetcher,
    identifier: str,
    *,
    request_log: list[str] | None = None,
) -> HKEXSecurity:
    """Resolve a public stock code/name to HKEXnews' internal ``stockId``."""

    for status in ("current", "delisted"):
        url = build_hkex_security_lookup_url(identifier, status=status)
        if request_log is not None:
            request_log.append(url)
        page = await fetcher.fetch(
            url,
            request_headers={
                "Referer": HKEX_TITLE_SEARCH,
                "Accept": "application/javascript,application/json;q=0.9,*/*;q=0.1",
            },
        )
        payload = _decode_jsonp(page.body)
        rows = payload.get("stockInfo", [])
        if not isinstance(rows, list):
            raise HKEXConnectorError("HKEX security lookup stockInfo is not a list")
        security = _select_security(rows, identifier.strip(), status=status)
        if security is not None:
            return security
    raise HKEXSecurityNotFound(f"HKEX security was not found: {identifier.strip()}")


def _announcement_from_row(row: dict[str, Any]) -> HKEXAnnouncement | None:
    file_link = str(row.get("FILE_LINK", "")).strip()
    if not file_link:
        return None
    display_link = str(row.get("DOD_WEB_PATH", "")).strip()
    return HKEXAnnouncement(
        news_id=str(row.get("NEWS_ID", "")).strip(),
        released_at=str(row.get("DATE_TIME", "")).strip(),
        stock_code=str(row.get("STOCK_CODE", "")).strip(),
        stock_name=html.unescape(str(row.get("STOCK_NAME", "")).strip()),
        title=html.unescape(str(row.get("TITLE", "")).strip()),
        category=html.unescape(str(row.get("LONG_TEXT", "")).strip()),
        file_type=str(row.get("FILE_TYPE", "")).strip().upper(),
        file_info=str(row.get("FILE_INFO", "")).strip(),
        document_url=urljoin(HKEX_ORIGIN, file_link),
        display_document_url=urljoin(HKEX_ORIGIN, display_link) if display_link else None,
    )


def _date_windows(start_date: date, end_date: date) -> tuple[tuple[date, date], ...]:
    if start_date > end_date:
        raise ValueError("start_date must not be after end_date")
    windows: list[tuple[date, date]] = []
    cursor = start_date
    while cursor <= end_date:
        window_end = min(cursor + timedelta(days=364), end_date)
        windows.append((cursor, window_end))
        cursor = window_end + timedelta(days=1)
    return tuple(windows)


def _release_sort_key(announcement: HKEXAnnouncement) -> tuple[datetime, str, str]:
    try:
        released = datetime.strptime(announcement.released_at, "%d/%m/%Y %H:%M")
    except ValueError:
        released = datetime.min
    return released, announcement.news_id, announcement.document_url


async def _search_window(
    fetcher: HKEXPageFetcher,
    security: HKEXSecurity,
    *,
    start_date: date,
    end_date: date,
    title: str,
    request_log: list[str],
) -> tuple[list[HKEXAnnouncement], bool]:
    row_range = 100
    while True:
        url = build_hkex_announcement_search_url(
            security,
            start_date=start_date,
            end_date=end_date,
            title=title,
            row_range=row_range,
        )
        request_log.append(url)
        page = await fetcher.fetch(
            url,
            request_headers={
                "Referer": HKEX_TITLE_SEARCH,
                "Accept": "application/json,text/javascript,*/*;q=0.1",
            },
        )
        rows, has_next, loaded, total = _decode_search_payload(page.body)
        truncated = has_next or loaded < total
        if truncated and row_range < 1000:
            row_range = min(row_range + 100, 1000)
            continue
        announcements = [
            announcement
            for row in rows
            if (announcement := _announcement_from_row(row)) is not None
        ]
        return announcements, truncated


async def _search_window_without_truncation(
    fetcher: HKEXPageFetcher,
    security: HKEXSecurity,
    *,
    start_date: date,
    end_date: date,
    title: str,
    request_log: list[str],
) -> list[HKEXAnnouncement]:
    announcements, truncated = await _search_window(
        fetcher,
        security,
        start_date=start_date,
        end_date=end_date,
        title=title,
        request_log=request_log,
    )
    if not truncated:
        return announcements
    if start_date == end_date:
        raise HKEXResultLimitError(
            f"HKEX result cap exceeded for {start_date.isoformat()}; refine title/category"
        )
    midpoint = start_date + (end_date - start_date) // 2
    left = await _search_window_without_truncation(
        fetcher,
        security,
        start_date=start_date,
        end_date=midpoint,
        title=title,
        request_log=request_log,
    )
    right = await _search_window_without_truncation(
        fetcher,
        security,
        start_date=midpoint + timedelta(days=1),
        end_date=end_date,
        title=title,
        request_log=request_log,
    )
    return [*left, *right]


async def search_hkex_announcements(
    fetcher: HKEXPageFetcher,
    identifier: str,
    *,
    start_date: date,
    end_date: date,
    title: str = "",
) -> HKEXSearchResult:
    """Resolve an issuer and return complete, de-duplicated official results.

    Searches longer than the HKEXnews form's one-year issuer window are split
    deterministically.  The site's "load more" protocol is replayed in
    100-record increments.  A capped window is bisected until complete, and a
    still-capped single day fails explicitly instead of silently losing rows.
    """

    if start_date > end_date:
        raise ValueError("start_date must not be after end_date")
    request_log: list[str] = []
    security = await resolve_hkex_security(fetcher, identifier, request_log=request_log)
    windows = _date_windows(start_date, end_date)
    announcements: list[HKEXAnnouncement] = []
    for window_start, window_end in windows:
        announcements.extend(
            await _search_window_without_truncation(
                fetcher,
                security,
                start_date=window_start,
                end_date=window_end,
                title=title.strip(),
                request_log=request_log,
            )
        )
    unique: dict[str, HKEXAnnouncement] = {}
    for announcement in announcements:
        key = announcement.news_id or announcement.document_url
        unique.setdefault(key, announcement)
    ordered = sorted(
        unique.values(),
        key=_release_sort_key,
        reverse=True,
    )
    return HKEXSearchResult(
        security=security,
        announcements=tuple(ordered),
        date_windows=windows,
        endpoint_requests=tuple(request_log),
    )
