from urllib.parse import parse_qs, urlsplit

import pytest

from trusted_researcher.acquisition.dart import (
    build_dart_company_search_url,
    extract_dart_replay_links,
)


def _by_relation(result, relation: str):
    return [item for item in result if item.relation == relation]


def test_build_keyless_company_search_is_a_replayable_get() -> None:
    url = build_dart_company_search_url(
        "SK하이닉스",
        page=2,
        start_date="20250101",
        end_date="20251231",
    )
    parsed = urlsplit(url)
    query = parse_qs(parsed.query, keep_blank_values=True)
    assert parsed.path == "/dsab007/detailSearch.ax"
    assert query["textCrpNm"] == ["SK하이닉스"]
    assert query["currentPage"] == ["2"]
    assert query["maxResults"] == ["100"]
    assert query["startDate"] == ["20250101"]
    assert query["endDate"] == ["20251231"]


@pytest.mark.parametrize(
    ("field", "value"),
    [("page", 0), ("page_size", 99), ("start_date", "2025-01-01")],
)
def test_company_search_rejects_invalid_bounds(field: str, value) -> None:
    kwargs = {field: value}
    with pytest.raises(ValueError):
        build_dart_company_search_url("SK하이닉스", **kwargs)


def test_search_shell_materializes_static_results_endpoint() -> None:
    links = extract_dart_replay_links(
        b"<html><body></body></html>",
        "text/html; charset=utf-8",
        "https://dart.fss.or.kr/dsab007/main.do?option=corp&textCrpNm=SK%20hynix",
    )
    search = _by_relation(links, "official-search-results")
    assert len(search) == 1
    assert parse_qs(urlsplit(search[0].url).query)["textCrpNm"] == ["SK hynix"]


def test_search_results_expose_filing_company_profile_and_next_page() -> None:
    body = """<html><body>
      <table><tr>
        <td><a href="javascript:openCorpInfoNew('00164779','x','y')">SK하이닉스</a></td>
        <td><a href="/dsaf001/main.do?rcpNo=20250319000665">사업보고서 (2024.12)</a></td>
        <td>SK하이닉스</td><td>2025.03.19</td>
      </tr></table>
      <a href="javascript:search(2);">2</a>
    </body></html>""".encode()
    base = build_dart_company_search_url(
        "SK하이닉스", start_date="20250101", end_date="20251231"
    )
    links = extract_dart_replay_links(body, "text/html; charset=utf-8", base)
    filing = _by_relation(links, "official-filing")[0]
    assert filing.url == (
        "https://englishdart.fss.or.kr/dsbh001/main.do?"
        "rcpNo=20250319000665"
    )
    assert "SK하이닉스" in filing.label
    assert "2025.03.19" in filing.label
    profile = _by_relation(links, "official-company-profile")[0]
    assert parse_qs(urlsplit(profile.url).query) == {"selectKey": ["00164779"]}
    page = _by_relation(links, "pagination")[0]
    query = parse_qs(urlsplit(page.url).query, keep_blank_values=True)
    assert query["currentPage"] == ["2"]
    assert query["textCrpNm"] == ["SK하이닉스"]
    assert query["startDate"] == ["20250101"]


def test_viewer_materializes_sections_attachments_and_pdf_landing() -> None:
    body = """<html><body>
      <script>
        var node1 = {};
        node1['text'] = "III. 재무에 관한 사항";
        node1['rcpNo'] = "20250319000665";
        node1['dcmNo'] = "10428620";
        node1['eleId'] = "17";
        node1['offset'] = "258553";
        node1['length'] = "3725726";
        node1['dtd'] = "dart4.xsd";
        node1['tocNo'] = "17";
        viewDoc("20250319000665", "10428620", "1", "941", "4516", "dart4.xsd", "");
        function ignored() { openPdfDownload('20250319000665', '10428620'); }
      </script>
      <select id="att"><option value="null">choose</option>
        <option value="rcpNo=20250319000665&amp;dcmNo=10428618">감사보고서</option>
      </select>
    </body></html>""".encode()
    links = extract_dart_replay_links(
        body,
        "text/html; charset=utf-8",
        "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20250319000665",
    )
    section = _by_relation(links, "report-section")[0]
    query = parse_qs(urlsplit(section.url).query)
    assert section.label == "III. 재무에 관한 사항"
    assert query["eleId"] == ["17"]
    assert query["offset"] == ["258553"]
    attachment = _by_relation(links, "attachment")[0]
    assert parse_qs(urlsplit(attachment.url).query)["dcmNo"] == ["10428618"]
    pdf_page = _by_relation(links, "pdf-download-page")[0]
    assert parse_qs(urlsplit(pdf_page.url).query)["dcm_no"] == ["10428620"]


def test_english_viewer_keeps_replay_chain_on_robots_accessible_mirror() -> None:
    body = """<html><body><script>
      var node1 = {};
      node1['text'] = "III. Financial Information";
      node1['rcpNo'] = "20250319000665";
      node1['dcmNo'] = "10428620";
      node1['eleId'] = "17";
      node1['offset'] = "258553";
      node1['length'] = "3725726";
      node1['dtd'] = "dart4.xsd";
    </script>
    <select id="att">
      <option value="rcpNo=20250319000665&amp;dcmNo=10428618">Audit Report</option>
    </select></body></html>""".encode()
    links = extract_dart_replay_links(
        body,
        "text/html; charset=utf-8",
        "https://englishdart.fss.or.kr/dsbh001/main.do?rcpNo=20250319000665",
    )
    section = _by_relation(links, "report-section")[0]
    assert section.url.startswith(
        "https://englishdart.fss.or.kr/report/eng/viewer.do?"
    )
    attachment = _by_relation(links, "attachment")[0]
    assert attachment.url.startswith(
        "https://englishdart.fss.or.kr/dsbh001/main.do?"
    )


def test_pdf_download_page_marks_extensionless_download_as_pdf() -> None:
    body = """<html><body><table><tr>
      <td>[SK하이닉스]사업보고서(2025.03.19).pdf</td>
      <td><a class="btnFile"
        href="/pdf/download/pdf.do?rcp_no=20250319000665&amp;dcm_no=10428620"></a></td>
    </tr></table></body></html>""".encode()
    links = extract_dart_replay_links(
        body,
        "text/html; charset=utf-8",
        "https://dart.fss.or.kr/pdf/download/main.do?rcp_no=20250319000665&dcm_no=10428620",
    )
    pdf = _by_relation(links, "official-pdf")[0]
    assert pdf.resource_type == "pdf"
    assert "사업보고서" in pdf.label
