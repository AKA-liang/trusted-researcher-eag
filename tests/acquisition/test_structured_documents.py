from __future__ import annotations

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

