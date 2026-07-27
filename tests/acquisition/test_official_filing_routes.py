from datetime import date
from urllib.parse import parse_qs, urlsplit

from trusted_researcher.acquisition.official_filing_routes import (
    derive_official_filing_routes,
)


AS_OF = date(2026, 7, 22)


def test_mainland_listing_question_covers_all_three_official_markets() -> None:
    routes = derive_official_filing_routes(
        question="调查长鑫科技上市后的竞争影响",
        subject_entities=["长鑫科技", "长鑫科技集团股份有限公司", "CXMT"],
        as_of=AS_OF,
    )
    exchanges = {route.exchange for route in routes}
    assert {"sse", "szse", "bse"} <= exchanges

    project = next(route for route in routes if route.kind == "sse_ipo_project_search")
    params = parse_qs(urlsplit(project.url).query, keep_blank_values=True)
    assert params["sqlId"] == ["SH_XM_LB"]
    assert params["keyword"] == ["长鑫科技"]
    assert project.access_mode == "json_api"
    assert any(route.kind == "szse_ipo_project_search" for route in routes)
    assert any(route.kind == "bse_ipo_project_files" for route in routes)


def test_observed_sse_identifiers_unlock_file_and_announcement_apis() -> None:
    routes = derive_official_filing_routes(
        question="核验发行上市最新状态",
        subject_entities=[],
        as_of=AS_OF,
        observed_texts=[
            '- result[0].stockAuditNum: "2170"',
            '- result[0].security_Code: "688825"',
        ],
    )
    by_kind = {route.kind: route for route in routes}
    assert parse_qs(urlsplit(by_kind["sse_ipo_project_files"].url).query)[
        "auditId"
    ] == ["2170"]
    company = parse_qs(urlsplit(by_kind["sse_company_announcements"].url).query)
    assert company["productId"] == ["688825"]
    assert company["endDate"] == ["2026-07-22"]


def test_mainland_security_codes_route_to_their_own_exchange() -> None:
    cases = [
        ("证券代码 688825", "sse_company_announcements", "sse"),
        ("证券代码 000001", "szse_company_announcements", "szse"),
        ("证券代码 920118", "bse_company_announcements", "bse"),
        ("证券代码 430047", "bse_company_announcements", "bse"),
    ]
    for observed, expected_kind, expected_exchange in cases:
        routes = derive_official_filing_routes(
            question="核验公司公告",
            subject_entities=[],
            as_of=AS_OF,
            observed_texts=[observed],
        )
        company_routes = [
            route for route in routes if route.capability == "company_announcements"
        ]
        assert [route.kind for route in company_routes] == [expected_kind]
        assert company_routes[0].exchange == expected_exchange


def test_explicit_mainland_exchange_does_not_inject_peer_market_searches() -> None:
    routes = derive_official_filing_routes(
        question="核验深交所 IPO 项目状态和招股书",
        subject_entities=["示例科技"],
        as_of=AS_OF,
    )
    assert {route.exchange for route in routes} == {"szse"}
    assert any(route.kind == "szse_ipo_project_search" for route in routes)


def test_sec_cik_unlocks_direct_submissions_json_and_atom_fallback() -> None:
    routes = derive_official_filing_routes(
        question="Check SEC EDGAR filing history and latest disclosure",
        subject_entities=["Apple Inc."],
        as_of=AS_OF,
        observed_texts=["CIK 320193"],
    )
    submissions = next(
        route for route in routes if route.kind == "sec_company_submissions"
    )
    assert submissions.url == "https://data.sec.gov/submissions/CIK0000320193.json"
    assert submissions.access_mode == "json_api"
    assert submissions.capability == "company_filings_and_history"
    assert any(route.kind == "sec_company_filings_atom" for route in routes)
    assert {route.exchange for route in routes} == {"sec"}


def test_hkex_and_korea_routes_are_market_specific_and_not_mislabeled_as_apis() -> None:
    hkex = derive_official_filing_routes(
        question="核验港交所上市公告和招股书，港股代码 0700",
        subject_entities=["Tencent Holdings"],
        as_of=AS_OF,
    )
    hk_route = next(route for route in hkex if route.kind == "hkex_title_search")
    assert hk_route.exchange == "hkex"
    assert hk_route.identifier == "0700"
    assert hk_route.access_mode == "browser_form"

    korea = derive_official_filing_routes(
        question="调查 SK hynix 的 KRX 公告与 DART filings",
        subject_entities=["SK hynix"],
        as_of=AS_OF,
        observed_texts=["KRX 000660"],
    )
    assert {route.exchange for route in korea} == {"krx", "dart"}
    assert {route.access_mode for route in korea} == {
        "browser_form",
        "json_api",
        "official_search",
    }
    assert any(route.identifier == "000660" for route in korea)
    lookup = next(route for route in korea if route.kind == "krx_issuer_lookup")
    assert "searchCorpName=000660" in lookup.url
    dart = next(
        route for route in korea if route.kind == "dart_company_disclosure_search"
    )
    dart_query = parse_qs(urlsplit(dart.url).query)
    assert urlsplit(dart.url).path == "/dsab007/detailSearch.ax"
    assert dart_query["textCrpNm"] == ["SK hynix"]
    assert dart_query["endDate"] == ["20260722"]
    assert dart.access_mode == "official_search"


def test_krx_lookup_result_unlocks_direct_official_disclosure_results() -> None:
    routes = derive_official_filing_routes(
        question="核验 SK hynix 的 KRX 最新公告",
        subject_entities=["SK hynix"],
        as_of=AS_OF,
        observed_texts=[
            '- [0].comabbrv: "SK하이닉스"',
            '- [0].isurcd: "00066"',
            '- [0].repisucd: "KR7000660001"',
            '- [0].repisusrtcd2: "000660"',
        ],
    )
    results = next(
        route for route in routes if route.kind == "krx_kind_disclosure_results"
    )
    params = parse_qs(urlsplit(results.url).query)
    assert params["method"] == ["mainDisclosureSearchResult"]
    assert params["isurCd"] == ["00066"]
    assert params["repIsuCd"] == ["KR7000660001"]
    assert params["repIsuSrtCd"] == ["A000660"]
    assert params["searchCorpName"] == ["SK하이닉스"]
    assert results.access_mode == "official_search"


def test_explicit_dart_request_routes_real_chinese_and_english_entity_names() -> None:
    routes = derive_official_filing_routes(
        question="请从 DART 调查海力士的官方资料",
        subject_entities=["SK hynix", "海力士"],
        as_of=AS_OF,
    )
    identifiers = {
        route.identifier
        for route in routes
        if route.kind == "dart_company_disclosure_search"
    }
    assert "SK hynix" in identifiers
    assert "海力士" in identifiers


def test_cross_market_question_routes_issuer_and_competitor_without_cross_polluting_terms() -> (
    None
):
    routes = derive_official_filing_routes(
        question="调查长鑫科技上市后对 SK hynix 的冲击和最新公告",
        subject_entities=["长鑫科技", "CXMT", "SK hynix", "海力士"],
        as_of=AS_OF,
    )
    assert {"sse", "szse", "bse", "krx", "dart"} <= {route.exchange for route in routes}
    mainland_identifiers = {
        route.identifier for route in routes if route.exchange in {"sse", "szse", "bse"}
    }
    korea_identifiers = {
        route.identifier for route in routes if route.exchange in {"krx", "dart"}
    }
    assert "SK hynix" not in mainland_identifiers
    assert "海力士" not in mainland_identifiers
    assert "长鑫科技" not in korea_identifiers


def test_unrelated_question_does_not_inject_exchange_routes() -> None:
    assert (
        derive_official_filing_routes(
            question="比较两个开源解析器的性能",
            subject_entities=["Example"],
            as_of=AS_OF,
        )
        == []
    )
