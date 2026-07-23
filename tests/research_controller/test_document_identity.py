from __future__ import annotations

from trusted_researcher.research_controller.contracts import (
    EvidenceSource,
    NavigationLead,
    QueryIntent,
    ResearchRunSpec,
)
from trusted_researcher.research_controller.document_identity import build_document_identity_audit


def _spec() -> ResearchRunSpec:
    return ResearchRunSpec(
        question="请获取优必选最新年度报告官方完整 PDF",
        minimum_dimensions=2,
        maximum_dimensions=2,
        maximum_queries=8,
        enabled_search_providers=["brave"],
    )


def _source(url: str) -> EvidenceSource:
    return EvidenceSource(
        requested_url=url,
        final_url=url,
        registrable_domain="hkexnews.hk",
        query_ids=["Q001"],
        dimension_ids=["D01"],
        intents=[QueryIntent.SUPPORT],
        status="fetched",
        content_type="application/pdf",
        replayable_block_count=20,
    )


def _lead(url: str, year: int) -> NavigationLead:
    return NavigationLead(
        url=url,
        from_url="https://www.ubtrobot.com/en/financial",
        hop=1,
        anchor_text=f"Annual Report {year}",
        relation="annual_report",
        resource_type="pdf",
        recommended_route="pdf_extract_and_render",
        priority=100,
        document_year=year,
    )


def test_interim_results_announcement_does_not_satisfy_annual_report_request() -> None:
    interim = "https://www1.hkexnews.hk/2025-interim.pdf"
    audit = build_document_identity_audit(
        spec=_spec(),
        evidence_sources=[_source(interim)],
        block_texts_by_url={
            interim: [
                "UBTECH ROBOTICS CORP LTD",
                "截至2025年6月30日止六个月之中期业绩公告",
            ]
        },
        navigation_leads=[],
    )
    assert audit.required_document_acquired is False
    assert audit.rejected_mismatched_urls == [interim]


def test_latest_offered_annual_report_must_be_the_one_acquired() -> None:
    report_2024 = "https://cdn.ubtrobot.com/annual-report-2024.pdf"
    report_2025 = "https://cdn.ubtrobot.com/annual-report-2025.pdf"
    leads = [_lead(report_2024, 2024), _lead(report_2025, 2025)]
    audit = build_document_identity_audit(
        spec=_spec(),
        evidence_sources=[_source(report_2024)],
        block_texts_by_url={report_2024: ["UBTECH ROBOTICS", "Annual Report 2024"]},
        navigation_leads=leads,
    )
    assert audit.required_document_acquired is True
    assert audit.latest_offered_year == 2025
    assert audit.latest_document_acquired is False

    audit = build_document_identity_audit(
        spec=_spec(),
        evidence_sources=[_source(report_2025)],
        block_texts_by_url={report_2025: ["UBTECH ROBOTICS", "Annual Report 2025"]},
        navigation_leads=leads,
    )
    assert audit.acquired_matching_years == [2025]
    assert audit.latest_document_acquired is True


def test_report_year_is_not_replaced_by_future_planning_years() -> None:
    url = "https://www1.hkexnews.hk/annual-report-2025.pdf"
    spec = _spec().model_copy(
        update={
            "subject_domains": ["hkexnews.hk"],
            "required_document_identity_terms": ["UBTECH", "9880"],
        }
    )
    source = _source(url).model_copy(
        update={"document_year": 2025, "document_identity_label": "UBTECH Annual Report 2025"}
    )
    audit = build_document_identity_audit(
        spec=spec,
        evidence_sources=[source],
        block_texts_by_url={
            url: [
                "UBTECH ROBOTICS CORP LTD (Stock Code 9880) Annual Report 2025",
                "The Group plans to reach the target in 2027 and expects further growth in 2028.",
            ]
        },
        navigation_leads=[],
    )
    assert audit.acquired_matching_years == [2025]
    assert audit.future_reference_years == [2027, 2028]
    assert audit.forward_looking_years == [2027, 2028]


def test_official_request_rejects_non_subject_mirror() -> None:
    url = "https://mirror.example/ubtech-annual-report-2025.pdf"
    spec = _spec().model_copy(
        update={
            "subject_domains": ["ubtrobot.com", "hkexnews.hk"],
            "required_document_identity_terms": ["UBTECH"],
        }
    )
    source = _source(url).model_copy(update={"registrable_domain": "mirror.example"})
    audit = build_document_identity_audit(
        spec=spec,
        evidence_sources=[source],
        block_texts_by_url={url: ["UBTECH Annual Report 2025"]},
        navigation_leads=[],
    )
    assert audit.required_document_acquired is False
    assert audit.rejected_mismatched_urls == [url]


def test_prospectus_obligation_uses_the_nearby_entity_not_an_unrelated_issuer() -> None:
    cxmt_url = "https://static.sse.com.cn/cxmt-prospectus.pdf"
    hynix_url = "https://www.skhynix.com/us-prospectus.html"
    spec = ResearchRunSpec(
        question="核验 CXMT 的招股说明书和监管文件，并评估其对 SK hynix 的影响。",
        minimum_dimensions=2,
        maximum_dimensions=2,
        maximum_queries=8,
        enabled_search_providers=["brave"],
        subject_domains=["sse.com.cn", "skhynix.com"],
        required_document_identity_terms=["CXMT", "SK hynix"],
    )
    hynix_source = _source(hynix_url).model_copy(
        update={"registrable_domain": "skhynix.com", "content_type": "text/html"}
    )
    missing = build_document_identity_audit(
        spec=spec,
        evidence_sources=[hynix_source],
        block_texts_by_url={hynix_url: ["SK hynix public offering prospectus"]},
        navigation_leads=[],
    )
    assert missing.required_document_type == "prospectus_or_regulatory_filing"
    assert missing.required_document_acquired is False
    assert missing.rejected_mismatched_urls == [hynix_url]

    cxmt_source = _source(cxmt_url).model_copy(
        update={"registrable_domain": "sse.com.cn"}
    )
    acquired = build_document_identity_audit(
        spec=spec,
        evidence_sources=[cxmt_source],
        block_texts_by_url={
            cxmt_url: ["CXMT 长鑫科技首次公开发行股票并在科创板上市招股意向书"]
        },
        navigation_leads=[],
    )
    assert acquired.required_document_acquired is True
    assert acquired.acquired_matching_urls == [cxmt_url]
