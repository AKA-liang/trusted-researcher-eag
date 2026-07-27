from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from trusted_researcher.acquisition.hkex_connector import (
    HKEXResultLimitError,
    HKEXSecurity,
    build_hkex_announcement_search_url,
    build_hkex_security_lookup_url,
    resolve_hkex_security,
    search_hkex_announcements,
)


@dataclass
class _Page:
    body: bytes


class _FakeFetcher:
    def __init__(self, handler):
        self.handler = handler
        self.requests: list[tuple[str, dict[str, str] | None]] = []

    async def fetch(self, url: str, *, request_headers=None):
        self.requests.append((url, request_headers))
        return _Page(self.handler(url))


def _search_payload(rows, *, loaded=None, total=None, has_next=False) -> bytes:
    loaded = len(rows) if loaded is None else loaded
    total = len(rows) if total is None else total
    return json.dumps(
        {
            "result": json.dumps(rows),
            "hasNextRow": has_next,
            "rowRange": loaded,
            "loadedRecord": loaded,
            "recordCnt": total,
        }
    ).encode()


def _announcement(news_id: str, released_at: str, path: str) -> dict[str, str]:
    return {
        "NEWS_ID": news_id,
        "DATE_TIME": released_at,
        "STOCK_CODE": "09880",
        "STOCK_NAME": "UBTECH ROBOTICS",
        "TITLE": "Annual Report 2025",
        "LONG_TEXT": "Financial Statements &#x2f; ESG Information",
        "FILE_TYPE": "PDF",
        "FILE_INFO": "14MB",
        "FILE_LINK": path,
        "DOD_WEB_PATH": "",
    }


def test_build_urls_preserves_official_query_contract() -> None:
    lookup = parse_qs(urlsplit(build_hkex_security_lookup_url("0700", status="current")).query)
    assert lookup == {
        "lang": ["EN"],
        "type": ["A"],
        "name": ["0700"],
        "market": ["SEHK"],
        "callback": ["callback"],
    }
    search = build_hkex_announcement_search_url(
        HKEXSecurity(7609, "00700", "TENCENT", "current"),
        start_date=date(2026, 1, 1),
        end_date=date(2026, 7, 23),
        title="annual report",
        row_range=200,
    )
    params = parse_qs(urlsplit(search).query, keep_blank_values=True)
    assert params["stockId"] == ["7609"]
    assert params["fromDate"] == ["20260101"]
    assert params["toDate"] == ["20260723"]
    assert params["title"] == ["annual report"]
    assert params["rowRange"] == ["200"]
    assert params["sortByOptions"] == ["DateTime"]


@pytest.mark.asyncio
async def test_resolve_security_uses_exact_normalized_code_not_warrant_substring() -> None:
    body = (
        'callback({"more":"0","stockInfo":['
        '{"stockId":7609,"code":"00700","name":"TENCENT"},'
        '{"stockId":12319,"code":"02700","name":"OTHER"}]});'
    ).encode()
    fetcher = _FakeFetcher(lambda _url: body)
    security = await resolve_hkex_security(fetcher, "0700")
    assert security == HKEXSecurity(7609, "00700", "TENCENT", "current")
    assert len(fetcher.requests) == 1
    assert fetcher.requests[0][1]["Referer"].endswith("titlesearch.xhtml?lang=en")


@pytest.mark.asyncio
async def test_search_splits_long_dates_loads_more_and_returns_original_document_url() -> None:
    def handler(url: str) -> bytes:
        parts = urlsplit(url)
        params = parse_qs(parts.query)
        if parts.path.endswith("/partial.do"):
            return (
                'callback({"more":"0","stockInfo":['
                '{"stockId":1000208870,"code":"09880","name":"UBTECH ROBOTICS"}]});'
            ).encode()
        start = params["fromDate"][0]
        row_range = int(params["rowRange"][0])
        if row_range == 100:
            return _search_payload([], loaded=100, total=101, has_next=True)
        suffix = start
        return _search_payload(
            [
                _announcement(
                    f"N{suffix}",
                    f"23/07/{start[:4]} 09:00",
                    f"/listedco/listconews/sehk/{start[:4]}/0723/{suffix}.pdf",
                )
            ],
            loaded=101,
            total=101,
        )

    fetcher = _FakeFetcher(handler)
    result = await search_hkex_announcements(
        fetcher,
        "9880",
        start_date=date(2025, 1, 1),
        end_date=date(2026, 7, 23),
        title="annual report",
    )

    assert result.security.code == "09880"
    assert result.date_windows == (
        (date(2025, 1, 1), date(2025, 12, 31)),
        (date(2026, 1, 1), date(2026, 7, 23)),
    )
    assert len(result.announcements) == 2
    assert all(item.document_url.startswith("https://www1.hkexnews.hk/listedco/") for item in result.announcements)
    row_ranges = [
        parse_qs(urlsplit(url).query)["rowRange"][0]
        for url in result.endpoint_requests
        if "titleSearchServlet.do" in url
    ]
    assert row_ranges == ["100", "200", "100", "200"]


@pytest.mark.asyncio
async def test_capped_window_is_bisected_instead_of_silently_truncated() -> None:
    def handler(url: str) -> bytes:
        parts = urlsplit(url)
        params = parse_qs(parts.query)
        if parts.path.endswith("/partial.do"):
            return (
                'callback({"more":"0","stockInfo":['
                '{"stockId":7609,"code":"00700","name":"TENCENT"}]});'
            ).encode()
        start = params["fromDate"][0]
        end = params["toDate"][0]
        row_range = int(params["rowRange"][0])
        if start != end:
            return _search_payload([], loaded=row_range, total=1001, has_next=True)
        return _search_payload(
            [_announcement(start, f"{start[-2:]}/07/{start[:4]} 09:00", f"/{start}.pdf")]
        )

    result = await search_hkex_announcements(
        _FakeFetcher(handler),
        "0700",
        start_date=date(2026, 7, 22),
        end_date=date(2026, 7, 23),
    )
    assert {announcement.news_id for announcement in result.announcements} == {
        "20260722",
        "20260723",
    }


@pytest.mark.asyncio
async def test_single_day_over_cap_fails_explicitly() -> None:
    def handler(url: str) -> bytes:
        if urlsplit(url).path.endswith("/partial.do"):
            return (
                'callback({"more":"0","stockInfo":['
                '{"stockId":7609,"code":"00700","name":"TENCENT"}]});'
            ).encode()
        row_range = int(parse_qs(urlsplit(url).query)["rowRange"][0])
        return _search_payload([], loaded=row_range, total=1001, has_next=True)

    with pytest.raises(HKEXResultLimitError):
        await search_hkex_announcements(
            _FakeFetcher(handler),
            "0700",
            start_date=date(2026, 7, 23),
            end_date=date(2026, 7, 23),
        )
