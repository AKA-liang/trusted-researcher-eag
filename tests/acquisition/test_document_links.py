from trusted_researcher.acquisition.document_links import extract_document_links


def test_extract_document_links_preserves_anchor_and_routes_pdf() -> None:
    body = b"""
    <html><head><link rel="canonical" href="/policy"></head><body>
      <a href="/security/report.pdf" rel="nofollow">Audit report</a>
      <a href="https://provider.example/privacy">Provider privacy</a>
      <a href="https://subject.example/page">self</a>
    </body></html>
    """
    result = extract_document_links(body, "text/html", "https://subject.example/page")
    assert result["canonical_url"] == "https://subject.example/policy"
    assert result["link_text_is_evidence"] is False
    assert len(result["links"]) == 2
    pdf = next(item for item in result["links"] if item["resource_type"] == "pdf")
    assert pdf["anchor_text"] == "Audit report"
    assert pdf["rel"] == ["nofollow"]


def test_markdown_link_text_is_metadata_not_evidence() -> None:
    body = b"Read [Data policy](https://example.com/data) and https://example.com/security"
    result = extract_document_links(body, "text/markdown", "https://subject.example/root")
    assert result["outbound_urls"] == ["https://example.com/data", "https://example.com/security"]
    assert result["links"][0]["anchor_text"] == "Data policy"
    assert result["link_text_is_evidence"] is False


def test_extract_feed_and_sitemap_link_relations_from_html_head() -> None:
    body = b"""<html><head>
      <link rel='alternate' type='application/rss+xml' title='News feed' href='/feed.xml'>
      <link rel='sitemap' href='/sitemap.xml'>
    </head><body></body></html>"""
    result = extract_document_links(body, "text/html", "https://example.com/research")
    assert set(result["outbound_urls"]) == {
        "https://example.com/feed.xml",
        "https://example.com/sitemap.xml",
    }
    assert all(item["resource_type"] == "structured" for item in result["links"])


def test_extract_safe_urls_from_download_buttons_without_executing_script() -> None:
    body = b"""<html><body>
      <button data-download='/reports/2025.pdf'>Download annual report</button>
      <button onclick="window.open('/reports/2024.pdf')">Previous report</button>
    </body></html>"""
    result = extract_document_links(body, "text/html", "https://ir.example.com/reports")
    assert result["outbound_urls"] == [
        "https://ir.example.com/reports/2024.pdf",
        "https://ir.example.com/reports/2025.pdf",
    ]
    assert all(item["resource_type"] == "pdf" for item in result["links"])
    assert all(item["rel"] == ["script-discovered"] for item in result["links"])
