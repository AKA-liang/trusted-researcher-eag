from __future__ import annotations

import asyncio
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import httpx

from trusted_researcher.llm.base import StructuredModelResponse
from trusted_researcher.acquisition.contracts import SearchPage
from trusted_researcher.research_controller import controller as controller_module
from trusted_researcher.research_controller.assessment import (
    assess_coverage,
    build_dynamic_stop_audit,
    decide_stop,
)
from trusted_researcher.research_controller.controller import (
    _CandidateDeadlineExceeded,
    _CandidateProgress,
    _PooledCandidate,
    _await_with_progress_deadlines,
    _apply_document_navigation_policy,
    _build_temporal_audit,
    _inject_subject_seeds,
    _merge_navigation_leads,
    _select_candidates,
)
from trusted_researcher.research_controller.contracts import (
    EvidenceSource,
    DocumentIdentityAudit,
    NavigationLead,
    QueryAttempt,
    QueryIntent,
    ResearchRunSpec,
    ResearchRoundProgress,
    StopOutcome,
    TemporalAudit,
)
from trusted_researcher.research_controller.navigation_frontier import rank_navigation_links
from trusted_researcher.research_controller.temporal import (
    derive_temporal_requirement,
    text_matches_target,
)
from trusted_researcher.research_controller.planner import (
    PlannerDraft,
    materialize_plan,
    normalize_planner_payload,
    plan_research,
)


def _dimension(label: str, token: str) -> dict[str, Any]:
    return {
        "label": label,
        "research_goal": f"Test the documented boundaries and changes for {label}",
        "keywords": [token, f"{token} policy"],
        "required_source_roles": ["official primary", "independent counterevidence"],
        "importance": "critical",
        "queries": [
            {
                "intent": intent,
                "text": f"{token} {intent} full source",
                "source_intent": "official" if intent == "support" else "counterevidence",
                "include_domains": [],
                "exclude_domains": [],
            }
            for intent in ("support", "counterevidence", "limitation", "change_history")
        ],
    }


def _spec() -> ResearchRunSpec:
    return ResearchRunSpec(
        question="What are the documented policy boundaries?",
        as_of=date(2026, 7, 21),
        minimum_dimensions=2,
        maximum_dimensions=2,
        maximum_queries=8,
        maximum_rounds=2,
        maximum_fetches=4,
        enabled_search_providers=["exa"],
    )


def _plan():
    draft = PlannerDraft.model_validate(
        {"dimensions": [_dimension("Retention", "retention"), _dimension("Training", "training")]}
    )
    return materialize_plan(
        draft,
        spec=_spec(),
        planner_provider="fake",
        planner_model="fake-model",
    )


def test_materialize_plan_assigns_stable_ids_and_all_query_intents() -> None:
    plan = _plan()
    assert [item.id for item in plan.dimensions] == ["D01", "D02"]
    assert [item.id for item in plan.queries] == [f"Q{index:03d}" for index in range(1, 9)]
    assert all({query.intent for query in item.queries} == set(QueryIntent) for item in plan.dimensions)


def test_duplicate_intent_cannot_pass_as_a_complete_dimension() -> None:
    value = _dimension("Retention", "retention")
    value["queries"][3]["intent"] = "support"
    draft = PlannerDraft.model_validate({"dimensions": [value, _dimension("Training", "training")]})
    with pytest.raises(ValueError):
        materialize_plan(
            draft,
            spec=_spec(),
            planner_provider="fake",
            planner_model="fake-model",
        )


def test_planner_format_normalization_is_explicit_and_content_preserving() -> None:
    value = {"dimensions": [_dimension("Retention", "retention")]}
    value["dimensions"][0]["keywords"] = "retention, zero data retention"
    normalized, repairs = normalize_planner_payload(value)
    assert normalized["dimensions"][0]["keywords"] == ["retention", "zero data retention"]
    assert repairs == ["dimensions.0.keywords:comma_string_to_list"]
    assert value["dimensions"][0]["keywords"] == "retention, zero data retention"


def test_unavailable_provider_does_not_count_as_query_attempt() -> None:
    plan = _plan()
    attempts = [
        QueryAttempt(
            round_number=1,
            query_id=query.id,
            provider="exa",
            status="unavailable",
            error_code="provider_not_configured",
        )
        for query in plan.queries
    ]
    coverage = assess_coverage(
        spec=_spec(),
        plan=plan,
        query_attempts=attempts,
        evidence_sources=[],
        candidate_urls_by_dimension={"D01": set(), "D02": set()},
        block_texts_by_url={},
    )
    assert all(not item.attempted_intents for item in coverage)
    assert all(any(gap.kind == "query_not_attempted" for gap in item.gaps) for item in coverage)


def test_full_text_and_all_adversarial_paths_are_required_for_acquisition_sufficient() -> None:
    spec = _spec()
    plan = _plan()
    attempts = [
        QueryAttempt(
            round_number=1,
            query_id=query.id,
            provider="exa",
            status="succeeded",
            candidate_count=1,
        )
        for query in plan.queries
    ]
    sources = []
    texts: dict[str, list[str]] = {}
    candidates: dict[str, set[str]] = {}
    for dimension in plan.dimensions:
        url = f"https://example-{dimension.id.lower()}.com/source"
        sources.append(
            EvidenceSource(
                requested_url=url,
                final_url=url,
                registrable_domain=f"example-{dimension.id.lower()}.com",
                query_ids=[query.id for query in dimension.queries],
                dimension_ids=[dimension.id],
                intents=list(QueryIntent),
                status="fetched",
                content_type="text/html",
                render_mode="http",
                replayable_block_count=2,
            )
        )
        texts[url] = [f"This source discusses {dimension.keywords[0]} policy boundaries."]
        candidates[dimension.id] = {url}
    coverage = assess_coverage(
        spec=spec,
        plan=plan,
        query_attempts=attempts,
        evidence_sources=sources,
        candidate_urls_by_dimension=candidates,
        block_texts_by_url=texts,
    )
    assert all(not item.gaps for item in coverage)
    decision = decide_stop(
        round_number=1,
        spec=spec,
        coverage=coverage,
        query_attempts=attempts,
        newly_replayable_sources=2,
        remaining_candidate_count=5,
    )
    assert decision.outcome == StopOutcome.ACQUISITION_SUFFICIENT


def test_required_official_source_role_cannot_be_satisfied_by_a_mirror() -> None:
    spec = _spec().model_copy(update={"subject_domains": ["official.example"]})
    plan = _plan()
    attempts = [
        QueryAttempt(
            round_number=1,
            query_id=query.id,
            provider="exa",
            status="succeeded",
            candidate_count=1,
        )
        for query in plan.queries
    ]
    mirror_url = "https://mirror.example/privacy"
    sources = [
        EvidenceSource(
            requested_url=mirror_url,
            final_url=mirror_url,
            registrable_domain="mirror.example",
            query_ids=[query.id for query in plan.queries],
            dimension_ids=[dimension.id for dimension in plan.dimensions],
            intents=list(QueryIntent),
            status="fetched",
            content_type="text/html",
            render_mode="http",
            replayable_block_count=2,
        )
    ]
    coverage = assess_coverage(
        spec=spec,
        plan=plan,
        query_attempts=attempts,
        evidence_sources=sources,
        candidate_urls_by_dimension={dimension.id: {mirror_url} for dimension in plan.dimensions},
        block_texts_by_url={
            mirror_url: ["retention training policy boundary full text"]
        },
    )
    assert all(
        any(gap.kind.value == "required_source_role_missing" for gap in item.gaps)
        for item in coverage
    )


class _FakeProvider:
    name = "fake"
    model = "fake-model"

    def generate_json(self, **_: Any) -> StructuredModelResponse:
        return StructuredModelResponse(
            content={
                "dimensions": [
                    _dimension("Retention", "retention"),
                    _dimension("Training", "training"),
                ]
            },
            model=self.model,
            request_id="fake-request",
            latency_ms=1.0,
            input_tokens=10,
            prompt_cache_hit_tokens=0,
            prompt_cache_miss_tokens=10,
            output_tokens=20,
            total_tokens=30,
            finish_reason="stop",
        )


class _FakeStore:
    def __init__(self) -> None:
        self.saved: list[dict[str, Any]] = []
        self.finished: list[dict[str, Any]] = []

    def save_json(self, **kwargs: Any) -> tuple[UUID, str, str]:
        self.saved.append(kwargs)
        return uuid4(), "object-key", "0" * 64

    def start_model_run(self, **_: Any) -> UUID:
        return uuid4()

    def finish_model_run(self, **kwargs: Any) -> None:
        self.finished.append(kwargs)

    def append_event(self, *_: Any, **__: Any) -> None:
        return None


def test_planner_persists_input_output_plan_and_model_completion() -> None:
    store = _FakeStore()
    plan, artifact_id = plan_research(
        _spec(), task_id=uuid4(), store=store, provider=_FakeProvider()
    )
    assert artifact_id
    assert [item["artifact_kind"] for item in store.saved] == [
        "research_planning_input",
        "research_planning_model_output",
        "research_plan",
    ]
    assert store.finished[0]["error_code"] is None
    assert len(plan.queries) == 8


def test_candidate_selection_does_not_mark_failed_paths_as_covered_before_fetch() -> None:
    first = _PooledCandidate(
        url="https://example.com/blocked",
        title="Retention changelog",
        best_rank=1,
        dimension_ids={"D01"},
        intents={QueryIntent.CHANGE_HISTORY},
        discovery_text="retention changelog",
    )
    second = _PooledCandidate(
        url="https://other.example/replacement",
        title="Retention history",
        best_rank=2,
        dimension_ids={"D01"},
        intents={QueryIntent.CHANGE_HISTORY},
        discovery_text="retention history",
    )
    selected_pairs: set[tuple[str, QueryIntent]] = set()
    selected_domains: set[str] = set()
    selected = _select_candidates(
        {first.url: first, second.url: second},
        visited=set(),
        selected_pairs=selected_pairs,
        selected_domains=selected_domains,
        dimension_keywords={"D01": ["retention"]},
        limit=1,
    )
    assert selected
    assert selected_pairs == set()
    assert selected_domains == set()


@pytest.mark.asyncio
async def test_discovery_retries_transient_provider_transport_error(monkeypatch) -> None:
    plan = _plan()

    class FlakyProvider:
        def __init__(self) -> None:
            self.calls = 0

        async def search(self, query):
            self.calls += 1
            if self.calls == 1:
                raise httpx.ConnectError("temporary connection failure")
            return SearchPage(
                provider="exa",
                query=query,
                candidates=[],
                elapsed_ms=1.0,
            )

    provider = FlakyProvider()
    monkeypatch.setattr(
        controller_module,
        "configured_providers",
        lambda client, names: {"exa": provider},
    )
    store = _FakeStore()
    actions = []
    attempts, _, _, configured, unavailable = await controller_module._discover(
        spec=_spec(),
        plan=plan,
        plan_artifact_id=uuid4(),
        store=store,
        task_id=uuid4(),
        client=object(),
        actions=actions,
    )
    assert configured == ["exa"]
    assert unavailable == []
    assert provider.calls == len(plan.queries) + 1
    assert attempts[0].status == "succeeded"
    assert attempts[0].diagnostics["provider_attempt_count"] == 2


def test_annual_report_links_become_ranked_navigation_candidates() -> None:
    body = b"""<html><head><link rel='alternate' type='application/rss+xml' href='/feed.xml'></head>
    <body><a href='/reports/ubtech-2024-annual-report-en.pdf'>2024 Annual Report</a>
    <a href='/reports/ubtech-2024-annual-report-zh.pdf'>2024\xe5\xb9\xb4\xe5\xba\xa6\xe6\x8a\xa5\xe5\x91\x8a</a>
    <a href='/careers'>Careers</a></body></html>"""
    _, leads = rank_navigation_links(
        body=body,
        content_type="text/html",
        base_url="https://ir.ubtrobot.com/reports",
        hop=1,
        query_ids=["Q001"],
        dimension_ids=["D01"],
        intents=[QueryIntent.SUPPORT],
        topic_keywords=["UBTECH", "annual report", "\u4f18\u5fc5\u9009\u5e74\u62a5"],
        subject_domains=["ubtrobot.com"],
        temporal_requirement=derive_temporal_requirement("\u4f18\u5fc5\u9009\u5e74\u62a5"),
        minimum_priority=60,
        limit=10,
    )
    annual_reports = [lead for lead in leads if lead.relation == "annual_report"]
    assert len(annual_reports) == 2
    assert {lead.document_equivalence_key for lead in annual_reports} == {
        "annual-report:ubtrobot.com:2024"
    }
    assert all(lead.recommended_route == "pdf_extract_and_render" for lead in annual_reports)
    assert all(lead.link_text_is_evidence is False for lead in leads)
    assert not any("careers" in lead.url for lead in leads)


def test_generic_annual_report_and_social_share_links_cannot_cross_entity_boundary() -> None:
    body = """<html><body><h1>海阳科技 2025 年年度报告</h1>
    <a href='/files/haiyang-2025-annual-report.pdf'>2025 年度报告</a>
    <a href='https://www.facebook.com/sharer.php?u=x'>分享年报</a>
    </body></html>""".encode()
    _, leads = rank_navigation_links(
        body=body,
        content_type="text/html",
        base_url="https://news.example.com/haiyang-report",
        hop=1,
        query_ids=["Q001"],
        dimension_ids=["D01"],
        intents=[QueryIntent.SUPPORT],
        topic_keywords=["优必选", "UBTECH", "年报"],
        subject_domains=["ubtrobot.com", "hkexnews.hk"],
        temporal_requirement=derive_temporal_requirement("优必选年报"),
        minimum_priority=60,
        limit=10,
    )
    assert leads == []


def test_unrelated_official_footer_pdf_does_not_block_temporal_navigation() -> None:
    body = """<html><head><meta charset='utf-8'></head><body>
    <a href='/article/188/detail/101.html'>智元第5000台通用具身机器人量产下线</a>
    <a href='/public/uploads/file/privacy.pdf'>智元官网隐私政策</a>
    </body></html>""".encode()
    _, leads = rank_navigation_links(
        body=body,
        content_type="text/html",
        base_url="https://www.agibot.com.cn/article/315/detail/171.html",
        hop=1,
        query_ids=["Q001"],
        dimension_ids=["D01"],
        intents=[QueryIntent.SUPPORT],
        topic_keywords=["智元", "第5000台", "量产里程碑"],
        subject_domains=["agibot.com.cn"],
        temporal_requirement=derive_temporal_requirement("智元第5000台何时下线"),
        minimum_priority=60,
        limit=10,
    )
    assert [lead.relation for lead in leads] == ["target_event"]
    assert "detail/101" in leads[0].url


def test_exact_target_in_title_outranks_page_that_only_mentions_target() -> None:
    exact = _PooledCandidate(
        url="https://official.example/5000",
        title="第5000台机器人下线",
        best_rank=3,
        dimension_ids={"D01"},
        intents={QueryIntent.SUPPORT},
        discovery_text="第5000台机器人下线",
        temporal_target_match=True,
        temporal_target_title_match=True,
    )
    mention = _PooledCandidate(
        url="https://official.example/15000",
        title="第15000台机器人下线",
        best_rank=1,
        dimension_ids={"D01"},
        intents={QueryIntent.SUPPORT},
        discovery_text="回顾第5000台，今天第15000台下线",
        temporal_target_match=True,
    )
    selected = _select_candidates(
        {exact.url: exact, mention.url: mention},
        visited=set(),
        selected_pairs=set(),
        selected_domains=set(),
        dimension_keywords={"D01": ["第5000台", "机器人"]},
        limit=1,
        preferred_domains={"official.example"},
    )
    assert selected == [exact]


def test_official_domain_candidate_outranks_generic_document_match() -> None:
    generic = _PooledCandidate(
        url="https://news.example.com/unrelated-annual-report",
        title="2025 annual report",
        best_rank=1,
        dimension_ids={"D01"},
        intents={QueryIntent.SUPPORT},
        discovery_text="2025 annual report PDF",
    )
    official = _PooledCandidate(
        url="https://www1.hkexnews.hk/ubtech-annual-report.pdf",
        title="UBTECH annual report 2025",
        best_rank=4,
        dimension_ids={"D01"},
        intents={QueryIntent.SUPPORT},
        discovery_text="UBTECH annual report 2025",
    )
    selected = _select_candidates(
        {generic.url: generic, official.url: official},
        visited=set(),
        selected_pairs=set(),
        selected_domains=set(),
        dimension_keywords={"D01": ["UBTECH", "annual report"]},
        limit=1,
        preferred_domains={"hkexnews.hk", "ubtrobot.com"},
    )
    assert selected == [official]


def test_uncovered_search_path_outranks_archive_navigation_candidate() -> None:
    archive = _PooledCandidate(
        url="https://www.ubtrobot.com/reports/2024.pdf",
        title="Annual Report 2024",
        best_rank=999,
        dimension_ids={"D01"},
        intents={QueryIntent.SUPPORT},
        discovery_text="UBTECH Annual Report 2024",
        navigation_priority=40,
        navigation_relations={"annual_report_archive"},
        discovery_methods={"page_link"},
    )
    exchange = _PooledCandidate(
        url="https://www1.hkexnews.hk/reports/2025.pdf",
        title="UBTECH Annual Report 2025",
        best_rank=2,
        dimension_ids={"D02"},
        intents={QueryIntent.SUPPORT},
        discovery_text="UBTECH Annual Report 2025",
    )
    selected = _select_candidates(
        {archive.url: archive, exchange.url: exchange},
        visited=set(),
        selected_pairs={("D01", QueryIntent.SUPPORT)},
        selected_domains={"ubtrobot.com"},
        dimension_keywords={"D01": ["UBTECH"], "D02": ["UBTECH"]},
        limit=1,
        preferred_domains={"ubtrobot.com", "hkexnews.hk"},
    )
    assert selected == [exchange]


def test_configured_subject_domains_add_deterministic_official_seeds() -> None:
    draft = PlannerDraft(
        dimensions=[_dimension("Official source", "annual report"), _dimension("Filing", "filing")]
    )
    plan = materialize_plan(
        draft,
        spec=_spec(),
        planner_provider="test",
        planner_model="test",
    )
    spec = _spec().model_copy(
        update={"subject_domains": ["issuer.example", "exchange.example"]}
    )
    pool: dict[str, _PooledCandidate] = {}
    candidates = {dimension.id: set() for dimension in plan.dimensions}
    _inject_subject_seeds(
        spec=spec,
        plan=plan,
        pool=pool,
        candidate_urls_by_dimension=candidates,
    )
    assert "https://issuer.example/" in pool
    assert "https://issuer.example/sitemap.xml" in pool
    assert pool["https://issuer.example/"].discovery_methods == {
        "configured_subject_seed"
    }
    assert pool["https://issuer.example/"].intents == {QueryIntent.SUPPORT}


def test_annual_report_document_year_uses_report_year_not_release_date() -> None:
    body = b"""<html><body><a href='/files/released/2026/04/report.pdf'>
    2026-04-14 Annual Report 2025 Learn More</a></body></html>"""
    _, leads = rank_navigation_links(
        body=body,
        content_type="text/html",
        base_url="https://www.ubtrobot.com/en/financial",
        hop=1,
        query_ids=["Q001"],
        dimension_ids=["D01"],
        intents=[QueryIntent.SUPPORT],
        topic_keywords=["UBTECH", "annual report"],
        subject_domains=["ubtrobot.com"],
        temporal_requirement=derive_temporal_requirement("latest UBTECH annual report"),
        minimum_priority=60,
        limit=10,
    )
    assert leads[0].document_year == 2025
    assert leads[0].document_equivalence_key == "annual-report:ubtrobot.com:2025"


def test_official_financial_page_is_a_high_priority_document_hub() -> None:
    body = b"<html><body><a href='/en/financial'>Financial Reports</a></body></html>"
    _, leads = rank_navigation_links(
        body=body,
        content_type="text/html",
        base_url="https://www.ubtrobot.com/en/investor-relations",
        hop=1,
        query_ids=["Q001"],
        dimension_ids=["D01"],
        intents=[QueryIntent.SUPPORT],
        topic_keywords=["UBTECH", "annual report"],
        subject_domains=["ubtrobot.com"],
        temporal_requirement=derive_temporal_requirement("latest UBTECH annual report"),
        minimum_priority=60,
        limit=10,
    )
    assert leads[0].relation == "document_hub"
    assert leads[0].priority >= 99


def test_latest_annual_report_policy_downgrades_archives_and_adjacent_pdfs() -> None:
    leads = [
        NavigationLead(
            url=f"https://official.example/{year}.pdf",
            from_url="https://official.example/financial",
            hop=1,
            relation="annual_report",
            resource_type="pdf",
            recommended_route="pdf_extract_and_render",
            priority=100,
            document_year=year,
        )
        for year in (2024, 2025)
    ]
    leads.append(
        NavigationLead(
            url="https://official.example/announcement.pdf",
            from_url="https://official.example/investors",
            hop=1,
            relation="document_download",
            resource_type="pdf",
            recommended_route="pdf_extract_and_render",
            priority=96,
        )
    )
    _apply_document_navigation_policy("请获取最新年度报告", leads)
    assert leads[0].relation == "annual_report_archive"
    assert leads[0].priority == 40
    assert leads[1].relation == "annual_report"
    assert leads[1].priority == 100
    assert leads[2].relation == "adjacent_document"
    assert leads[2].priority == 55


def test_navigation_leads_merge_into_live_pool_with_parent_and_hop() -> None:
    lead = NavigationLead(
        url="https://official.example/reports/2025.pdf",
        from_url="https://official.example/investors",
        hop=1,
        anchor_text="2025 annual report",
        relation="annual_report",
        resource_type="pdf",
        recommended_route="pdf_extract_and_render",
        priority=95,
        dimension_ids=["D01"],
        query_ids=["Q001"],
        intents=[QueryIntent.SUPPORT],
        topic_keywords=["annual report"],
    )
    pool: dict[str, _PooledCandidate] = {}
    dimensions = {"D01": set()}
    assert _merge_navigation_leads(
        pool=pool,
        leads=[lead],
        candidate_urls_by_dimension=dimensions,
        maximum_candidates=5,
    ) == 1
    candidate = pool[lead.url]
    assert candidate.navigation_hop == 1
    assert candidate.discovered_from_urls == {lead.from_url}
    assert candidate.navigation_relations == {"annual_report"}
    assert dimensions["D01"] == {lead.url}
    assert _merge_navigation_leads(
        pool=pool,
        leads=[lead],
        candidate_urls_by_dimension=dimensions,
        maximum_candidates=5,
    ) == 0

    alias = lead.model_copy(
        update={
            "url": "https://www.official.example/reports/2025.pdf",
            "from_url": "https://www.official.example/financial",
        }
    )
    assert _merge_navigation_leads(
        pool=pool,
        leads=[alias],
        candidate_urls_by_dimension=dimensions,
        maximum_candidates=5,
    ) == 0
    assert len(pool) == 1
    assert "www_alias_deduplicated" in alias.reasons


def test_exact_milestone_is_not_replaced_by_newer_event() -> None:
    temporal_spec = _spec().model_copy(
        update={"question": "\u667a\u5143\u7b2c 5000 \u53f0\u4eba\u5f62\u673a\u5668\u4eba\u4f55\u65f6\u4e0b\u7ebf\uff0c\u6b64\u540e\u6700\u65b0\u91cc\u7a0b\u7891\u662f\u4ec0\u4e48\uff1f"}
    )
    draft = PlannerDraft.model_validate(
        {"dimensions": [_dimension("Milestone", "\u667a\u5143"), _dimension("Sales", "robot sales")]}
    )
    plan = materialize_plan(
        draft,
        spec=temporal_spec,
        planner_provider="fake",
        planner_model="fake-model",
    )
    target_query = next(query for query in plan.queries if query.temporal_role == "target_event")
    latest_query = next(query for query in plan.queries if query.temporal_role == "latest_update")
    assert "5000" in target_query.text
    assert "\u6700\u65b0\u8fdb\u5c55" in latest_query.text
    attempts = [
        QueryAttempt(
            round_number=1,
            query_id=query_id,
            provider="brave",
            status="succeeded",
            candidate_count=1,
        )
        for query_id in (target_query.id, latest_query.id)
    ]
    latest_url = "https://official.example/news/2026-07-10/10000"
    sources = [
        EvidenceSource(
            requested_url=latest_url,
            final_url=latest_url,
            registrable_domain="official.example",
            query_ids=[latest_query.id],
            dimension_ids=["D01"],
            intents=[QueryIntent.CHANGE_HISTORY],
            status="fetched",
            replayable_block_count=1,
        )
    ]
    audit = _build_temporal_audit(
        spec=temporal_spec,
        plan=plan,
        query_attempts=attempts,
        evidence_sources=sources,
        block_texts_by_url={latest_url: ["\u667a\u5143\u7b2c10000\u53f0\u4eba\u5f62\u673a\u5668\u4eba\u5df2\u4e0b\u7ebf"]},
    )
    assert audit.target_query_attempted is True
    assert audit.target_event_found is False
    assert audit.latest_update_checked is True
    assert audit.latest_update_fresh is True
    assert audit.newer_event_required is True
    assert audit.newer_milestones == [10000]

    coverage = assess_coverage(
        spec=temporal_spec,
        plan=plan,
        query_attempts=attempts,
        evidence_sources=sources,
        candidate_urls_by_dimension={"D01": {latest_url}, "D02": set()},
        block_texts_by_url={latest_url: ["\u667a\u5143\u7b2c10000\u53f0\u4eba\u5f62\u673a\u5668\u4eba\u5df2\u4e0b\u7ebf"]},
        temporal_audit=audit,
    )
    assert any(
        gap.kind.value == "target_event_not_found"
        for gap in coverage[0].gaps
    )

    missing_latest = audit.model_copy(
        update={"target_event_found": True, "newer_milestones": []}
    )
    coverage = assess_coverage(
        spec=temporal_spec,
        plan=plan,
        query_attempts=attempts,
        evidence_sources=sources,
        candidate_urls_by_dimension={"D01": {latest_url}, "D02": set()},
        block_texts_by_url={latest_url: ["\u667a\u5143\u7b2c5000\u53f0\u673a\u5668\u4eba\u4e0b\u7ebf"]},
        temporal_audit=missing_latest,
    )
    assert any(
        gap.kind.value == "latest_milestone_not_found"
        for gap in coverage[0].gaps
    )


def test_milestone_number_matching_has_strict_numeric_boundaries() -> None:
    requirement = derive_temporal_requirement("智元第5000台机器人何时下线")
    assert text_matches_target("智元第5000台机器人下线", requirement) is True
    assert text_matches_target("智元5000台机器人下线", requirement) is True
    assert text_matches_target("智元第15000台机器人下线", requirement) is False
    assert text_matches_target("智元第50000台机器人下线", requirement) is False


def test_explicit_intermediate_milestone_is_a_hypothesis_not_a_presumed_fact() -> None:
    spec = _spec().model_copy(
        update={
            "question": (
                "智元第5000台机器人何时下线？建立5000→10000→最新里程碑时间线"
            )
        }
    )
    draft = PlannerDraft.model_validate(
        {"dimensions": [_dimension("Milestone", "智元"), _dimension("Context", "robot")]}
    )
    plan = materialize_plan(
        draft,
        spec=spec,
        planner_provider="fake",
        planner_model="fake-model",
    )
    query_ids = [query.id for query in plan.queries]
    attempts = [
        QueryAttempt(
            round_number=1,
            query_id=query_id,
            provider="brave",
            status="succeeded",
            candidate_count=1,
        )
        for query_id in query_ids
    ]
    url = "https://official.example/timeline"
    source = EvidenceSource(
        requested_url=url,
        final_url=url,
        registrable_domain="official.example",
        query_ids=query_ids,
        dimension_ids=["D01", "D02"],
        intents=list(QueryIntent),
        status="fetched",
        replayable_block_count=2,
    )
    texts = ["智元第5000台机器人下线", "智元第15000台机器人下线"]
    audit = _build_temporal_audit(
        spec=spec,
        plan=plan,
        query_attempts=attempts,
        evidence_sources=[source],
        block_texts_by_url={url: texts},
    )
    assert audit.hypothesized_milestones == [5000, 10000]
    assert audit.observed_milestones == [5000, 15000]
    assert audit.checked_milestone_hypotheses == [5000, 10000]
    assert audit.unconfirmed_milestone_hypotheses == [10000]
    assert audit.unchecked_milestone_hypotheses == []
    coverage = assess_coverage(
        spec=spec,
        plan=plan,
        query_attempts=attempts,
        evidence_sources=[source],
        candidate_urls_by_dimension={"D01": {url}, "D02": {url}},
        block_texts_by_url={url: texts},
        temporal_audit=audit,
    )
    assert not any(
        gap.kind.value == "milestone_hypothesis_not_checked"
        for gap in coverage[0].gaps
    )

    unchecked = audit.model_copy(
        update={
            "checked_milestone_hypotheses": [5000],
            "unconfirmed_milestone_hypotheses": [],
            "unchecked_milestone_hypotheses": [10000],
        }
    )
    coverage = assess_coverage(
        spec=spec,
        plan=plan,
        query_attempts=attempts,
        evidence_sources=[source],
        candidate_urls_by_dimension={"D01": {url}, "D02": {url}},
        block_texts_by_url={url: texts},
        temporal_audit=unchecked,
    )
    assert any(
        gap.kind.value == "milestone_hypothesis_not_checked"
        for gap in coverage[0].gaps
    )


def test_official_original_requirement_is_bound_to_exact_target_event() -> None:
    spec = _spec().model_copy(
        update={
            "question": "智元第5000台机器人何时下线？请取得官方原文",
            "subject_domains": ["agibot.com.cn"],
        }
    )
    draft = PlannerDraft.model_validate(
        {"dimensions": [_dimension("Milestone", "智元"), _dimension("Context", "robot")]}
    )
    plan = materialize_plan(
        draft,
        spec=spec,
        planner_provider="fake",
        planner_model="fake-model",
    )
    query_ids = [query.id for query in plan.queries]
    attempts = [
        QueryAttempt(
            round_number=1,
            query_id=query_id,
            provider="brave",
            status="succeeded",
            candidate_count=1,
        )
        for query_id in query_ids
    ]
    media_url = "https://media.example/5000"
    source = EvidenceSource(
        requested_url=media_url,
        final_url=media_url,
        registrable_domain="media.example",
        query_ids=query_ids,
        dimension_ids=["D01", "D02"],
        intents=list(QueryIntent),
        status="fetched",
        replayable_block_count=1,
    )
    texts = ["智元第5000台机器人正式下线"]
    audit = _build_temporal_audit(
        spec=spec,
        plan=plan,
        query_attempts=attempts,
        evidence_sources=[source],
        block_texts_by_url={media_url: texts},
    )
    assert audit.target_event_found is True
    assert audit.official_target_event_required is True
    assert audit.target_event_official_found is False
    coverage = assess_coverage(
        spec=spec,
        plan=plan,
        query_attempts=attempts,
        evidence_sources=[source],
        candidate_urls_by_dimension={"D01": {media_url}, "D02": {media_url}},
        block_texts_by_url={media_url: texts},
        temporal_audit=audit,
    )
    assert any(
        gap.kind.value == "target_event_official_not_found"
        for gap in coverage[0].gaps
    )


def test_interactive_browser_rules_require_explicit_owner_authorization() -> None:
    with pytest.raises(ValueError, match="owner_authorized"):
        ResearchRunSpec.model_validate(
            {
                **_spec().model_dump(mode="json"),
                "interactive_browser_rules": [
                    {
                        "domain": "example.com",
                        "steps": [{"action": "click", "selector": "#load-more"}],
                    }
                ],
            }
        )


def test_acquisition_wall_clock_budget_prevents_another_round() -> None:
    spec = _spec()
    plan = _plan()
    coverage = assess_coverage(
        spec=spec,
        plan=plan,
        query_attempts=[],
        evidence_sources=[],
        candidate_urls_by_dimension={"D01": {"https://example.com/a"}, "D02": set()},
        block_texts_by_url={},
    )
    decision = decide_stop(
        round_number=1,
        spec=spec,
        coverage=coverage,
        query_attempts=[
            QueryAttempt(
                round_number=1,
                query_id=plan.queries[0].id,
                provider="brave",
                status="succeeded",
            )
        ],
        newly_replayable_sources=0,
        remaining_candidate_count=10,
        acquisition_time_exhausted=True,
    )
    assert decision.outcome == StopOutcome.EXHAUSTED
    assert "maximum acquisition wall-clock budget reached" in decision.reasons


@pytest.mark.asyncio
async def test_progressing_slow_candidate_is_not_killed_by_idle_deadline() -> None:
    progress = _CandidateProgress()

    async def progressing() -> str:
        for byte_count in range(1, 7):
            await asyncio.sleep(0.015)
            progress.update("http_body_progress", {"byte_count": byte_count})
        return "complete"

    result = await _await_with_progress_deadlines(
        progressing(), progress=progress, idle_seconds=0.04, hard_seconds=0.3
    )
    assert result == "complete"
    assert progress.byte_count == 6


@pytest.mark.asyncio
async def test_active_candidate_renews_bounded_work_lease() -> None:
    progress = _CandidateProgress()

    async def slower_than_one_lease() -> str:
        for byte_count in range(1, 10):
            await asyncio.sleep(0.01)
            progress.update("http_body_progress", {"byte_count": byte_count})
        return "complete"

    result = await _await_with_progress_deadlines(
        slower_than_one_lease(),
        progress=progress,
        idle_seconds=0.03,
        hard_seconds=0.04,
        maximum_progress_extensions=2,
        absolute_hard_seconds=0.14,
    )
    assert result == "complete"
    assert any(
        item["phase"] == "candidate_progress_lease_extended"
        for item in progress.events
    )


@pytest.mark.asyncio
async def test_idle_and_hard_deadlines_are_distinct() -> None:
    idle_progress = _CandidateProgress()

    async def stalled() -> None:
        await asyncio.sleep(1)

    with pytest.raises(_CandidateDeadlineExceeded) as idle_error:
        await _await_with_progress_deadlines(
            stalled(), progress=idle_progress, idle_seconds=0.02, hard_seconds=0.2
        )
    assert idle_error.value.code == "candidate_idle_deadline_exceeded"

    hard_progress = _CandidateProgress()

    async def endless_progress() -> None:
        while True:
            await asyncio.sleep(0.005)
            hard_progress.update(
                "http_body_progress", {"byte_count": hard_progress.byte_count + 1}
            )

    with pytest.raises(_CandidateDeadlineExceeded) as hard_error:
        await _await_with_progress_deadlines(
            endless_progress(), progress=hard_progress, idle_seconds=0.03, hard_seconds=0.06
        )
    assert hard_error.value.code == "candidate_hard_deadline_exceeded"


def _closure_ready_inputs():
    spec = _spec().model_copy(update={"maximum_fetches": 8})
    plan = _plan()
    attempts = [
        QueryAttempt(
            round_number=1,
            query_id=query.id,
            provider="exa",
            status="succeeded",
            candidate_count=2,
        )
        for query in plan.queries
    ]
    sources: list[EvidenceSource] = []
    texts: dict[str, list[str]] = {}
    candidates: dict[str, set[str]] = {}
    for dimension in plan.dimensions:
        candidates[dimension.id] = set()
        for number in (1, 2):
            url = f"https://{dimension.id.lower()}-source-{number}.example/full"
            candidates[dimension.id].add(url)
            sources.append(
                EvidenceSource(
                    requested_url=url,
                    final_url=url,
                    registrable_domain=f"{dimension.id.lower()}-source-{number}.example",
                    query_ids=[query.id for query in dimension.queries],
                    dimension_ids=[dimension.id],
                    intents=list(QueryIntent),
                    status="fetched",
                    content_type="text/html",
                    render_mode="http",
                    raw_artifact_id=uuid4(),
                    parsed_blocks_artifact_id=uuid4(),
                    replayable_block_count=2,
                )
            )
            texts[url] = [f"Full original evidence about {dimension.keywords[0]} boundaries."]
    coverage = assess_coverage(
        spec=spec,
        plan=plan,
        query_attempts=attempts,
        evidence_sources=sources,
        candidate_urls_by_dimension=candidates,
        block_texts_by_url=texts,
    )
    return spec, plan, attempts, sources, coverage


def test_dynamic_stop_requires_a_confirmation_round_then_closes_generically() -> None:
    spec, plan, attempts, sources, coverage = _closure_ready_inputs()
    progress = [
        ResearchRoundProgress(
            round_number=1,
            newly_replayable_sources=4,
            new_distinct_domains=4,
            new_dimension_intent_pairs=8,
            remaining_candidate_count=4,
        )
    ]
    first = build_dynamic_stop_audit(
        round_number=1,
        spec=spec,
        plan=plan,
        coverage=coverage,
        evidence_sources=sources,
        temporal_audit=TemporalAudit(),
        document_identity_audit=DocumentIdentityAudit(),
        pending_high_value_navigation_count=0,
        remaining_candidate_count=4,
        round_progress=progress,
    )
    by_id = {gate.id: gate for gate in first.gates}
    assert by_id["specified_event_and_latest"].status.value == "not_applicable"
    assert by_id["navigation_and_documents"].status.value == "not_applicable"
    assert by_id["marginal_information_gain"].status.value == "pending"
    first_decision = decide_stop(
        round_number=1,
        spec=spec,
        coverage=coverage,
        query_attempts=attempts,
        newly_replayable_sources=4,
        remaining_candidate_count=4,
        closure_audit=first,
    )
    assert first_decision.outcome == StopOutcome.CONTINUE

    progress.append(
        ResearchRoundProgress(
            round_number=2,
            newly_replayable_sources=1,
            new_distinct_domains=0,
            new_dimension_intent_pairs=0,
            new_high_value_navigation_leads=0,
            remaining_candidate_count=3,
        )
    )
    second = build_dynamic_stop_audit(
        round_number=2,
        spec=spec,
        plan=plan,
        coverage=coverage,
        evidence_sources=sources,
        temporal_audit=TemporalAudit(),
        document_identity_audit=DocumentIdentityAudit(),
        pending_high_value_navigation_count=0,
        remaining_candidate_count=3,
        round_progress=progress,
        previous_audit=first,
    )
    assert second.all_applicable_gates_passed
    decision = decide_stop(
        round_number=2,
        spec=spec,
        coverage=coverage,
        query_attempts=attempts,
        newly_replayable_sources=1,
        remaining_candidate_count=3,
        closure_audit=second,
    )
    assert decision.outcome == StopOutcome.ACQUISITION_SUFFICIENT


def test_temporal_gate_activates_only_for_evidence_established_target() -> None:
    spec, plan, _, sources, coverage = _closure_ready_inputs()
    temporal = TemporalAudit(
        target_terms=["第10000台"],
        target_number=10000,
        target_query_attempted=True,
        target_event_found=False,
        latest_update_query_attempted=True,
    )
    audit = build_dynamic_stop_audit(
        round_number=1,
        spec=spec,
        plan=plan,
        coverage=coverage,
        evidence_sources=sources,
        temporal_audit=temporal,
        document_identity_audit=DocumentIdentityAudit(),
        pending_high_value_navigation_count=0,
        remaining_candidate_count=0,
        round_progress=[ResearchRoundProgress(round_number=1)],
    )
    gate = next(item for item in audit.gates if item.id == "specified_event_and_latest")
    assert gate.status.value == "failed"
    assert "specified_event_and_latest" in audit.blocking_gate_ids


def test_latest_only_question_activates_freshness_without_inventing_an_event() -> None:
    spec = _spec().model_copy(
        update={"question": "What is the latest current policy state as of today?"}
    )
    draft = PlannerDraft.model_validate(
        {"dimensions": [_dimension("Retention", "retention"), _dimension("Training", "training")]}
    )
    plan = materialize_plan(
        draft,
        spec=spec,
        planner_provider="fake",
        planner_model="fake-model",
    )
    latest_queries = [query for query in plan.queries if query.temporal_role == "latest_update"]
    assert len(latest_queries) == 1
    assert "latest current update as of" in latest_queries[0].text
    assert not any(query.temporal_role == "target_event" for query in plan.queries)
    audit = _build_temporal_audit(
        spec=spec,
        plan=plan,
        query_attempts=[],
        evidence_sources=[],
        block_texts_by_url={},
    )
    assert audit.target_terms == []
    assert audit.latest_update_required is True
    assert audit.latest_update_checked is False


def test_only_identified_conflicts_become_resolution_obligations() -> None:
    spec, plan, _, sources, coverage = _closure_ready_inputs()
    common = dict(
        round_number=2,
        spec=spec,
        plan=plan,
        coverage=coverage,
        evidence_sources=sources,
        temporal_audit=TemporalAudit(),
        document_identity_audit=DocumentIdentityAudit(),
        pending_high_value_navigation_count=0,
        remaining_candidate_count=0,
        round_progress=[ResearchRoundProgress(round_number=2)],
    )
    none_identified = build_dynamic_stop_audit(**common)
    conflict_gate = next(item for item in none_identified.gates if item.id == "key_conflicts")
    assert conflict_gate.status.value == "not_applicable"
    assert "not a claim" in conflict_gate.reason

    unresolved = build_dynamic_stop_audit(
        **common,
        registered_conflicts=[{"topic": "retention period", "status": "open"}],
    )
    conflict_gate = next(item for item in unresolved.gates if item.id == "key_conflicts")
    assert conflict_gate.status.value == "failed"
    assert "key_conflicts" in unresolved.blocking_gate_ids

    resolved = build_dynamic_stop_audit(
        **common,
        registered_conflicts=[
            {"topic": "retention period", "status": "resolved", "resolution": "scope differs"}
        ],
    )
    conflict_gate = next(item for item in resolved.gates if item.id == "key_conflicts")
    assert conflict_gate.status.value == "passed"
