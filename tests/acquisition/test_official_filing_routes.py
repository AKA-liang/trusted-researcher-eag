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
    assert parse_qs(urlsplit(by_kind["sse_ipo_project_files"].url).query)["auditId"] == [
        "2170"
    ]
    company = parse_qs(urlsplit(by_kind["sse_company_announcements"].url).query)
    assert company["productId"] == ["688825"]
    assert company["endDate"] == ["2026-07-22"]


def test_sec_cik_unlocks_direct_submissions_json_and_atom_fallback() -> None:
    routes = derive_official_filing_routes(
        question="Check SEC EDGAR filing history and latest disclosure",
        subject_entities=["Apple Inc."],
        as_of=AS_OF,
        observed_texts=["CIK 320193"],
    )
    submissions = next(route for route in routes if route.kind == "sec_company_submissions")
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
    assert {route.access_mode for route in korea} == {"browser_form"}
    assert any(route.identifier == "000660" for route in korea)


def test_cross_market_question_routes_issuer_and_competitor_without_cross_polluting_terms() -> None:
    routes = derive_official_filing_routes(
        question="调查长鑫科技上市后对 SK hynix 的冲击和最新公告",
        subject_entities=["长鑫科技", "CXMT", "SK hynix", "海力士"],
        as_of=AS_OF,
    )
    assert {"sse", "szse", "bse", "krx", "dart"} <= {
        route.exchange for route in routes
    }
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
