from __future__ import annotations

import json

from trusted_researcher.acquisition.structured_documents import normalize_structured_document
from trusted_researcher.research_controller.contracts import QueryIntent
from trusted_researcher.research_controller.navigation_frontier import rank_navigation_links
from trusted_researcher.research_controller.temporal import derive_temporal_requirement


def test_json_api_is_normalized_as_replayable_full_text() -> None:
    document = normalize_structured_document(
        b'{"milestone":{"units":5000,"status":"delivered"},"source":"official"}',
        "application/json",
    )
    assert document.kind == "json"
    assert document.discovery_only is False
    assert b"milestone.units: 5000" in document.markdown
    assert document.item_count == 3


def test_sitemap_is_discovery_only_and_yields_relevant_followup() -> None:
    body = b"""<?xml version='1.0'?>
    <urlset xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>
      <url><loc>https://ir.example.com/reports/2025-annual-report.pdf</loc></url>
      <url><loc>https://ir.example.com/careers</loc></url>
    </urlset>"""
    document = normalize_structured_document(body, "application/xml")
    assert document.kind == "sitemap"
    assert document.discovery_only is True
    _, leads = rank_navigation_links(
        body=document.markdown,
        content_type="text/markdown",
        base_url="https://ir.example.com/sitemap.xml",
        hop=2,
        query_ids=["Q001"],
        dimension_ids=["D01"],
        intents=[QueryIntent.SUPPORT],
        topic_keywords=["annual report"],
        subject_domains=["example.com"],
        temporal_requirement=derive_temporal_requirement("Example annual report"),
        minimum_priority=60,
        limit=10,
    )
    assert [lead.relation for lead in leads] == ["annual_report"]
    assert leads[0].hop == 2


def test_rss_feed_entries_remain_leads_not_evidence() -> None:
    body = b"""<rss version='2.0'><channel><title>News</title><item>
    <title>AgiBot 5000th robot milestone</title>
    <link>https://news.example.com/agibot-5000</link>
    <pubDate>Tue, 01 Jul 2025 00:00:00 GMT</pubDate>
    <description>Official milestone announcement.</description>
    </item></channel></rss>"""
    document = normalize_structured_document(body, "application/rss+xml")
    assert document.kind == "feed"
    assert document.discovery_only is True
    assert b"AgiBot 5000th robot milestone" in document.markdown
    assert b"https://news.example.com/agibot-5000" in document.markdown


def test_market_chart_json_becomes_dated_ohlc_and_drawdown_evidence() -> None:
    body = b'''{
      "chart": {"result": [{
        "meta": {"symbol": "000660.KS", "currency": "KRW", "exchangeName": "KSC", "gmtoffset": 32400, "exchangeTimezoneName": "Asia/Seoul"},
        "timestamp": [1753142400, 1753228800, 1753315200],
        "indicators": {"quote": [{
          "open": [100, 130, 90], "high": [110, 140, 100], "low": [95, 80, 85],
          "close": [100, 130, 91], "volume": [1, 2, 3]
        }]}
      }], "error": null}
    }'''
    document = normalize_structured_document(body, "application/json")
    text = document.markdown.decode("utf-8")
    assert document.kind == "market_chart"
    assert document.discovery_only is False
    assert "Symbol: 000660.KS" in text
    assert "Maximum peak-to-subsequent-trough drawdown: -30.0000%" in text
    assert "| 2025-07-22 | 100 | 110 | 95 | 100 | 1 |" in text


def test_naver_market_chart_json_preserves_symbol_dates_and_ohlc() -> None:
    body = b'''[
      {"localDate":"20250722","closePrice":100,"openPrice":98,"highPrice":105,"lowPrice":95,"accumulatedTradingVolume":10},
      {"localDate":"20250723","closePrice":80,"openPrice":99,"highPrice":100,"lowPrice":78,"accumulatedTradingVolume":20}
    ]'''
    document = normalize_structured_document(
        body,
        "application/json",
        source_url="https://api.stock.naver.com/chart/domestic/item/000660/day?startDateTime=202507220000",
    )
    text = document.markdown.decode("utf-8")
    assert document.kind == "market_chart"
    assert "Symbol: 000660" in text
    assert "Maximum peak-to-subsequent-trough drawdown: -20.0000%" in text
    assert "| 2025-07-23 | 99 | 100 | 78 | 80 | 20 |" in text


def test_sse_project_json_exposes_status_and_followup_api_link() -> None:
    body = json.dumps(
        {
            "sqlId": "SH_XM_LB",
            "result": [
                {
                    "stockAuditName": "长鑫科技集团股份有限公司",
                    "stockAuditNum": "2170",
                    "currStatus": 5,
                    "updateDate": "20260615090325",
                }
            ],
        },
        ensure_ascii=False,
    ).encode("utf-8")
    document = normalize_structured_document(body, "application/json")
    text = document.markdown.decode("utf-8")
    assert document.kind == "sse_official_records"
    assert "currStatus: 5" in text
    assert "sqlId=GP_COMMON_FILE_SEARCH" in text
    assert "auditId=2170" in text


def test_sse_file_json_exposes_static_official_pdf_link() -> None:
    body = json.dumps(
        {
            "sqlId": "GP_COMMON_FILE_SEARCH",
            "result": [
                {
                    "auditId": "2170",
                    "fileTitle": "长鑫科技科创板首次公开发行股票招股说明书（上会稿）",
                    "filePath": "/disclosure/announcement/c/202605/002170_test.pdf",
                    "fileUpdTime": "20260520164046",
                    "fileVersion": 2,
                }
            ],
        },
        ensure_ascii=False,
    ).encode("utf-8")
    document = normalize_structured_document(body, "application/json")
    text = document.markdown.decode("utf-8")
    assert "https://static.sse.com.cn/stock/disclosure/announcement/c/202605/002170_test.pdf" in text
    assert "fileVersion: 2" in text
