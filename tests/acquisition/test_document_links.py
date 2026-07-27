from trusted_researcher.acquisition.document_links import extract_document_links
from urllib.parse import parse_qs, urlsplit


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
    body = (
        b"Read [Data policy](https://example.com/data) and https://example.com/security"
    )
    result = extract_document_links(
        body, "text/markdown", "https://subject.example/root"
    )
    assert result["outbound_urls"] == [
        "https://example.com/data",
        "https://example.com/security",
    ]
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


def test_krx_javascript_disclosure_action_becomes_a_replayable_official_url() -> None:
    body = """<html><head><meta charset="utf-8"></head><body>
      <a href="#disc" onclick="openDisclsViewer('20260722000829',''); return false;"
         title="신규시설투자등">신규시설투자등</a>
    </body></html>""".encode("utf-8")
    result = extract_document_links(
        body,
        "text/html",
        "https://kind.krx.co.kr/disclosureSimpleSearch.do",
    )
    route = next(item for item in result["links"] if "searchInitInfo" in item["url"])
    parsed = urlsplit(route["url"])
    assert parsed.path == "/common/disclsviewer.do"
    assert parse_qs(parsed.query, keep_blank_values=True) == {
        "method": ["searchInitInfo"],
        "acptNo": ["20260722000829"],
        "docNo": [""],
    }
    assert route["anchor_text"] == "신규시설투자등"
    assert route["rel"] == ["script-discovered"]


def test_krx_viewer_selected_document_becomes_replayable_contents_request() -> None:
    body = """<html><head><meta charset="utf-8"></head><body>
      <select id="mainDoc" name="mainDoc">
        <option value="">본문선택</option>
        <option value="20260721004822|Y" selected>신규시설투자등 (2026.07.22)</option>
      </select>
    </body></html>""".encode("utf-8")
    result = extract_document_links(
        body,
        "text/html",
        "https://kind.krx.co.kr/common/disclsviewer.do?method=searchInitInfo&acptNo=20260722000829",
    )
    route = next(
        item for item in result["links"] if "method=searchContents" in item["url"]
    )
    parsed = urlsplit(route["url"])
    assert parse_qs(parsed.query) == {
        "method": ["searchContents"],
        "docNo": ["20260721004822"],
    }
    assert route["anchor_text"] == "신규시설투자등 (2026.07.22)"
    assert route["rel"] == ["script-discovered"]


def test_krx_contents_bridge_exposes_original_disclosure_html() -> None:
    body = b"""<html><head><script>
      parent.setPath('',
        'https://kind.krx.co.kr/external/2026/07/22/000829/20260721004822/61361.htm',
        '/external/2026/07/22/000829/20260721004822/61361','01','30');
    </script></head></html>"""
    result = extract_document_links(
        body,
        "text/html",
        "https://kind.krx.co.kr/common/disclsviewer.do?method=searchContents&docNo=20260721004822",
    )
    original = next(
        item for item in result["links"] if item["url"].endswith("/61361.htm")
    )
    assert original["anchor_text"] == "KRX official disclosure document"
    assert original["rel"] == ["script-discovered"]


def test_dart_extensionless_download_retains_pdf_routing() -> None:
    body = """<html><body><table><tr>
      <td>[SK하이닉스]사업보고서.pdf</td>
      <td><a href="/pdf/download/pdf.do?rcp_no=20250319000665&amp;dcm_no=10428620"></a></td>
    </tr></table></body></html>""".encode()
    result = extract_document_links(
        body,
        "text/html",
        "https://dart.fss.or.kr/pdf/download/main.do?rcp_no=20250319000665&dcm_no=10428620",
    )
    link = next(item for item in result["links"] if "/pdf/download/pdf.do" in item["url"])
    assert link["resource_type"] == "pdf"
    assert link["rel"] == ["official-pdf"]


def test_dart_search_prefers_robots_accessible_official_english_viewer() -> None:
    body = """<html><body><table><tr>
      <td>SK하이닉스</td>
      <td><a href="/dsaf001/main.do?rcpNo=20250319000665">사업보고서</a></td>
      <td>2025.03.19</td>
    </tr></table></body></html>""".encode()
    result = extract_document_links(
        body,
        "text/html; charset=utf-8",
        "https://dart.fss.or.kr/dsab007/detailSearch.ax?"
        "textCrpNm=SK%ED%95%98%EC%9D%B4%EB%8B%89%EC%8A%A4",
    )
    assert (
        "https://englishdart.fss.or.kr/dsbh001/main.do?"
        "rcpNo=20250319000665"
    ) in result["outbound_urls"]
    assert not any(
        "dart.fss.or.kr/dsaf001/main.do" in url
        for url in result["outbound_urls"]
    )
