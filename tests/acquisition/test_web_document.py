from trusted_researcher.acquisition.web_document import extract_web_document_metadata


def test_article_metadata_language_and_followable_links_are_extracted() -> None:
    body = b"""
    <html lang="ko"><head>
      <title>Annual report</title>
      <link rel="canonical" href="/reports/2026">
      <meta name="author" content="Issuer IR">
      <meta property="article:published_time" content="2026-03-20">
      <script type="application/ld+json">
        {"@type":"NewsArticle","dateModified":"2026-03-21"}
      </script>
    </head><body><article>
      <h1>2026 report</h1><p>2026 annual report filing.</p>
      <a href="/files/report.pdf">Full report</a>
    </article></body></html>
    """
    metadata = extract_web_document_metadata(
        body,
        base_url="https://issuer.example/news/1",
        visible_text="2026 annual report filing.",
        target_language="zh-CN",
    )
    assert metadata.canonical_url == "https://issuer.example/reports/2026"
    assert metadata.published_at == "2026-03-20"
    assert metadata.modified_at == "2026-03-21"
    assert metadata.authors == ["Issuer IR"]
    assert metadata.language.primary_language == "ko"
    assert metadata.language.translation_required
    assert any(
        link.kind == "document" and link.url.endswith("report.pdf")
        for link in metadata.links
    )
