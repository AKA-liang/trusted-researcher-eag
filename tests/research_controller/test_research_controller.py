from __future__ import annotations

import asyncio
from datetime import date
import json
from typing import Any
from uuid import UUID, uuid4

import pytest
import httpx
from pydantic import ValidationError

from trusted_researcher.llm.base import ModelProviderError, StructuredModelResponse
from trusted_researcher.acquisition.contracts import SearchPage
from trusted_researcher.research_controller import controller as controller_module
from trusted_researcher.research_controller.assessment import (
    _dimension_primary_requirement,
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
    _expand_hkex_connector_seeds,
    _expand_bse_connector_seeds,
    _expand_szse_connector_seeds,
    _inject_subject_seeds,
    _inject_market_data_seeds,
    _merge_navigation_leads,
    _navigation_lead_is_obligation,
    _provider_runtime_health,
    _runtime_unavailable_providers,
    _select_opendart_filing_rows,
    _select_candidates,
    _to_thread_with_stage_heartbeat,
)
from trusted_researcher.research_controller.contracts import (
    EvidenceSource,
    DocumentIdentityAudit,
    GapKind,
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
    hypothesized_milestones,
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


def test_research_spec_rejects_irrecoverably_corrupted_question_text() -> None:
    with pytest.raises(ValidationError, match="U\\+FFFD"):
        ResearchRunSpec(
            question="Investigate ���� corrupted input",
            minimum_dimensions=2,
            maximum_dimensions=2,
            maximum_queries=8,
            enabled_search_providers=["exa"],
        )


def test_research_spec_rejects_corrupted_matching_terms() -> None:
    with pytest.raises(ValidationError, match="U\\+FFFD"):
        ResearchRunSpec(
            question="Investigate the documented market event",
            minimum_dimensions=2,
            maximum_dimensions=2,
            maximum_queries=8,
            enabled_search_providers=["exa"],
            required_document_identity_terms=["CXMT", "����"],
        )


def test_planner_rejects_primary_role_without_primary_query() -> None:
    values = [_dimension("Issuer status", "issuer"), _dimension("Market", "market")]
    values[0]["queries"][0]["source_intent"] = "news"
    draft = PlannerDraft.model_validate({"dimensions": values})
    with pytest.raises(ValueError, match="no official or filing query"):
        materialize_plan(
            draft,
            spec=_spec(),
            planner_provider="fake",
            planner_model="fake-model",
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


def test_runtime_provider_with_no_success_is_reported_unavailable() -> None:
    attempts = [
        QueryAttempt(
            round_number=1,
            query_id="Q001",
            provider="brave",
            status="failed",
            error_code="usage_limit_exceeded",
        ),
        QueryAttempt(
            round_number=1,
            query_id="Q001",
            provider="searxng",
            status="failed",
            error_code="zero_candidates",
        ),
        QueryAttempt(
            round_number=1,
            query_id="Q001",
            provider="exa",
            status="succeeded",
            candidate_count=1,
        ),
    ]

    assert _runtime_unavailable_providers(
        ["brave", "exa", "searxng"], attempts
    ) == ["brave", "searxng"]

    health = {item.provider: item for item in _provider_runtime_health(
        ["brave", "exa", "searxng"], attempts
    )}
    assert health["exa"].state == "healthy"
    assert health["brave"].state == "unavailable"
    assert health["searxng"].zero_candidate_count == 1


def test_provider_partial_zero_recall_is_reported_degraded() -> None:
    attempts = [
        QueryAttempt(
            round_number=1,
            query_id="Q001",
            provider="searxng",
            status="succeeded",
            candidate_count=3,
        ),
        QueryAttempt(
            round_number=1,
            query_id="Q002",
            provider="searxng",
            status="failed",
            error_code="zero_candidates",
        ),
    ]
    health = _provider_runtime_health(["searxng"], attempts)[0]
    assert health.state == "degraded"
    assert health.success_rate == 0.5
    assert health.error_codes == {"zero_candidates": 1}


def test_primary_domains_are_scoped_to_the_dimension_not_the_global_subject_list() -> None:
    first = _dimension("Exchange price", "price")
    first["required_source_roles"] = ["交易所价格数据"]
    first["queries"][0]["source_intent"] = "general"
    first["queries"][0]["include_domains"] = ["krx.co.kr", "finance.yahoo.com"]
    second = _dimension("IPO filing", "prospectus")
    second["required_source_roles"] = ["公司招股文件", "交易所公告"]
    second["queries"][0]["source_intent"] = "filing"
    second["queries"][0]["include_domains"] = ["sse.com.cn"]
    plan = materialize_plan(
        PlannerDraft.model_validate({"dimensions": [first, second]}),
        spec=_spec(),
        planner_provider="fake",
        planner_model="fake-model",
    )
    required, roots = _dimension_primary_requirement(plan.dimensions[0])
    assert required is True
    assert roots == {"krx.co.kr", "yahoo.com"}
    required, roots = _dimension_primary_requirement(plan.dimensions[1])
    assert required is True
    assert roots == {"sse.com.cn"}


def test_counterevidence_media_domain_is_not_misclassified_as_primary() -> None:
    dimension = _dimension("IPO status", "listing")
    dimension["queries"][0]["source_intent"] = "official"
    dimension["queries"][0]["include_domains"] = ["sse.com.cn"]
    dimension["queries"][1]["source_intent"] = "counterevidence"
    dimension["queries"][1]["include_domains"] = ["reuters.com", "caixin.com"]
    plan = materialize_plan(
        PlannerDraft.model_validate(
            {"dimensions": [dimension, _dimension("Context", "market")]}
        ),
        spec=_spec(),
        planner_provider="fake",
        planner_model="fake-model",
    )
    required, roots = _dimension_primary_requirement(plan.dimensions[0])
    assert required is True
    assert roots == {"sse.com.cn"}


def test_primary_role_cannot_be_satisfied_by_paper_domain_alone() -> None:
    dimension = _dimension("Competition", "memory")
    dimension["queries"][0]["source_intent"] = "paper"
    dimension["queries"][0]["include_domains"] = ["analysis.example"]
    with pytest.raises(ValueError, match="no official or filing query"):
        materialize_plan(
            PlannerDraft.model_validate(
                {"dimensions": [dimension, _dimension("Context", "market")]}
            ),
            spec=_spec(),
            planner_provider="fake",
            planner_model="fake-model",
        )


def test_coverage_cannot_use_an_unrelated_subject_domain_as_primary_evidence() -> None:
    first = _dimension("SK hynix price", "SK hynix")
    first["required_source_roles"] = ["交易所价格数据"]
    first["queries"][0]["include_domains"] = ["krx.co.kr"]
    second = _dimension("CXMT filing", "CXMT")
    second["required_source_roles"] = ["公司招股文件", "交易所公告"]
    second["queries"][0]["source_intent"] = "filing"
    second["queries"][0]["include_domains"] = ["sse.com.cn"]
    plan = materialize_plan(
        PlannerDraft.model_validate({"dimensions": [first, second]}),
        spec=_spec(),
        planner_provider="fake",
        planner_model="fake-model",
    )
    source_url = "https://skhynix.com/"
    sources = [
        EvidenceSource(
            requested_url=source_url,
            final_url=source_url,
            registrable_domain="skhynix.com",
            dimension_ids=[plan.dimensions[1].id],
            query_ids=[plan.dimensions[1].queries[0].id],
            intents=[QueryIntent.SUPPORT],
            status="fetched",
            content_type="text/html",
            render_mode="http",
            replayable_block_count=1,
        )
    ]
    coverage = assess_coverage(
        spec=_spec().model_copy(
            update={"subject_domains": ["skhynix.com", "sse.com.cn"]}
        ),
        plan=plan,
        query_attempts=[],
        evidence_sources=sources,
        candidate_urls_by_dimension={plan.dimensions[1].id: {sources[0].requested_url}},
        block_texts_by_url={sources[0].requested_url: ["CXMT filing research text"]},
    )
    second_coverage = next(
        item for item in coverage if item.dimension_id == plan.dimensions[1].id
    )
    assert GapKind.REQUIRED_SOURCE_ROLE_MISSING in {
        gap.kind for gap in second_coverage.gaps
    }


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

    def save_artifact(self, **kwargs: Any) -> tuple[UUID, str, str]:
        self.saved.append(kwargs)
        return uuid4(), "object-key", "0" * 64

    def start_model_run(self, **_: Any) -> UUID:
        return uuid4()

    def finish_model_run(self, **kwargs: Any) -> None:
        self.finished.append(kwargs)

    def append_event(self, *_: Any, **__: Any) -> None:
        return None


@pytest.mark.asyncio
async def test_hkex_connector_expansion_persists_every_hop_and_injects_final_document() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404, request=request)
        if request.url.path.endswith("/partial.do"):
            return httpx.Response(
                200,
                text=(
                    'callback({"more":"0","stockInfo":['
                    '{"stockId":7609,"code":"00700","name":"TENCENT"}]});'
                ),
                headers={"content-type": "application/javascript"},
                request=request,
            )
        assert request.url.path.endswith("/titleSearchServlet.do")
        row = {
            "NEWS_ID": "N1",
            "DATE_TIME": "23/07/2026 09:00",
            "STOCK_CODE": "00700",
            "STOCK_NAME": "TENCENT",
            "TITLE": "Annual Report 2025",
            "LONG_TEXT": "Financial Statements",
            "FILE_TYPE": "PDF",
            "FILE_INFO": "10MB",
            "FILE_LINK": "/listedco/listconews/sehk/2026/0723/report.pdf",
            "DOD_WEB_PATH": "",
        }
        return httpx.Response(
            200,
            json={
                "result": json.dumps([row]),
                "hasNextRow": False,
                "loadedRecord": 1,
                "recordCnt": 1,
            },
            request=request,
        )

    spec = ResearchRunSpec(
        question="核验港交所 HKEX 0700 的年报与最新公告",
        subject_entities=["Tencent"],
        as_of=date(2026, 7, 23),
        minimum_dimensions=2,
        maximum_dimensions=2,
        maximum_queries=8,
        enabled_search_providers=["exa"],
    )
    store = _FakeStore()
    pool: dict[str, _PooledCandidate] = {}
    candidates = {dimension.id: set() for dimension in _plan().dimensions}

    async def resolver(_host: str, _port: int, _policy: Any) -> tuple[str, ...]:
        return ("1.1.1.1",)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        added = await _expand_hkex_connector_seeds(
            spec=spec,
            plan=_plan(),
            task_id=uuid4(),
            store=store,  # type: ignore[arg-type]
            client=client,
            resolver=resolver,  # type: ignore[arg-type]
            pool=pool,
            candidate_urls_by_dimension=candidates,
            actions=[],
        )

    assert added == 1
    candidate = pool[
        "https://www1.hkexnews.hk/listedco/listconews/sehk/2026/0723/report.pdf"
    ]
    assert candidate.providers == {"official_hkex_connector"}
    assert candidate.navigation_relations == {"official_exchange_disclosure"}
    kinds = [item["artifact_kind"] for item in store.saved]
    # One issuer lookup plus four bounded date windows; every response is
    # persisted even though only the final filing URL enters the fetch pool.
    assert kinds.count("official_connector_response") == 5
    assert "official_connector_result" in kinds


@pytest.mark.asyncio
async def test_szse_connector_executes_get_post_detail_and_injects_both_pdf_chains() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404, request=request)
        if request.url.path == "/api/ras/projectrends/query":
            return httpx.Response(
                200,
                json={
                    "pageIndex": 0,
                    "pageSize": 100,
                    "totalSize": 1,
                    "totalPage": 1,
                    "data": [{"prjid": 1003549, "cmpnm": "华润新能源"}],
                },
                request=request,
            )
        if request.url.path == "/api/ras/projectrends/details":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "prjid": 1003549,
                        "cmpnm": "华润新能源",
                        "cmpcode": "",
                        "prjst": "注册生效",
                        "updtdt": "2026-05-18",
                        "disclosureMaterials": [
                            {
                                "dfid": 1,
                                "dfnm": "招股说明书",
                                "dfext": "pdf",
                                "dfpth": "/UpFiles/prospectus.pdf",
                                "ddtime": "2026-05-05",
                            }
                        ],
                    }
                },
                request=request,
            )
        assert request.url.path == "/api/disc/announcement/annList"
        assert request.method == "POST"
        assert json.loads(request.content) == {
            "pageSize": 50,
            "pageNum": 1,
            "stock": ["000001"],
            "channelCode": ["listedNotice_disc"],
        }
        return httpx.Response(
            200,
            json={
                "announceCount": 1,
                "data": [
                    {
                        "annId": 2,
                        "title": "平安银行年度报告",
                        "publishTime": "2026-03-20",
                        "attachPath": "/disc/annual.pdf",
                        "attachFormat": "PDF",
                        "secCode": ["000001"],
                        "secName": ["平安银行"],
                    }
                ],
            },
            request=request,
        )

    spec = ResearchRunSpec(
        question="核验深交所 IPO 项目和上市公告，证券代码 000001",
        subject_entities=["华润"],
        as_of=date(2026, 7, 23),
        minimum_dimensions=2,
        maximum_dimensions=2,
        maximum_queries=8,
        enabled_search_providers=["exa"],
    )
    store = _FakeStore()
    pool: dict[str, _PooledCandidate] = {}
    candidates = {dimension.id: set() for dimension in _plan().dimensions}

    async def resolver(_host: str, _port: int, _policy: Any) -> tuple[str, ...]:
        return ("1.1.1.1",)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        added = await _expand_szse_connector_seeds(
            spec=spec,
            plan=_plan(),
            task_id=uuid4(),
            store=store,  # type: ignore[arg-type]
            client=client,
            resolver=resolver,  # type: ignore[arg-type]
            pool=pool,
            candidate_urls_by_dimension=candidates,
            actions=[],
        )

    assert added == 2
    assert any(url.endswith("/UpFiles/prospectus.pdf") for url in pool)
    assert any(url.endswith("/download/disc/annual.pdf") for url in pool)
    assert all(
        candidate.providers == {"official_szse_connector"}
        for candidate in pool.values()
    )
    summaries = [
        item
        for item in store.saved
        if item["artifact_kind"] == "official_connector_result"
    ]
    assert len(summaries) == 2
    assert all(item["value"]["complete_result_set"] for item in summaries)


@pytest.mark.asyncio
async def test_bse_connector_executes_bootstrap_post_detail_and_injects_pdf() -> None:
    def jsonp(value: Any) -> str:
        return f"callback({json.dumps(value, ensure_ascii=False)});"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404, request=request)
        if request.method == "GET":
            return httpx.Response(
                200,
                text="<html><body>BSE public search</body></html>",
                request=request,
            )
        assert request.method == "POST"
        if request.url.path.endswith("/infoResult.do"):
            return httpx.Response(
                200,
                text=jsonp(
                    [
                        {
                            "listInfo": {
                                "content": [{"id": 732}],
                                "number": 0,
                                "size": 20,
                                "totalElements": 1,
                                "totalPages": 1,
                            }
                        }
                    ]
                ),
                request=request,
            )
        if request.url.path.endswith("/infoDetailResult.do"):
            return httpx.Response(
                200,
                text=jsonp(
                    [
                        {
                            "projectNews": {
                                "id": 732,
                                "companyName": "环能涡轮",
                                "stockCode": "874798",
                                "status": "P03",
                            },
                            "files": [
                                {
                                    "companyCd": "874798",
                                    "companyName": "环能涡轮",
                                    "disclosureCode": "prospectus",
                                    "disclosureTitle": "招股说明书",
                                    "publishDate": "2026-07-10",
                                    "fileExt": "pdf",
                                    "destFilePath": "/disclosure/prospectus.pdf",
                                }
                            ],
                        }
                    ]
                ),
                request=request,
            )
        assert request.url.path.endswith("/zoneInfoResult.do")
        return httpx.Response(
            200,
            text=jsonp(
                [
                    {
                        "listInfo": {
                            "content": [],
                            "number": 0,
                            "size": 20,
                            "totalElements": 0,
                            "totalPages": 0,
                        }
                    }
                ]
            ),
            request=request,
        )

    spec = ResearchRunSpec(
        question="核验北交所 BSE IPO 项目状态和招股书",
        subject_entities=["环能涡轮"],
        as_of=date(2026, 7, 23),
        minimum_dimensions=2,
        maximum_dimensions=2,
        maximum_queries=8,
        enabled_search_providers=["exa"],
    )
    store = _FakeStore()
    pool: dict[str, _PooledCandidate] = {}
    candidates = {dimension.id: set() for dimension in _plan().dimensions}

    async def resolver(_host: str, _port: int, _policy: Any) -> tuple[str, ...]:
        return ("1.1.1.1",)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        added = await _expand_bse_connector_seeds(
            spec=spec,
            plan=_plan(),
            task_id=uuid4(),
            store=store,  # type: ignore[arg-type]
            client=client,
            resolver=resolver,  # type: ignore[arg-type]
            browser_channel=None,
            pool=pool,
            candidate_urls_by_dimension=candidates,
            actions=[],
        )

    assert added == 1
    candidate = pool["https://www.bse.cn/disclosure/prospectus.pdf"]
    assert candidate.providers == {"official_bse_connector"}
    summary = next(
        item
        for item in store.saved
        if item["artifact_kind"] == "official_connector_result"
    )
    assert summary["value"]["transport_modes"] == ["pinned_http"]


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


def test_planner_persists_invalid_json_and_retries() -> None:
    class FlakyProvider(_FakeProvider):
        def __init__(self) -> None:
            self.calls = 0

        def generate_json(self, **kwargs: Any) -> StructuredModelResponse:
            self.calls += 1
            if self.calls == 1:
                raise ModelProviderError(
                    "invalid_structured_response",
                    "invalid JSON",
                    raw_content='{"dimensions":',
                    diagnostics={
                        "json_error_line": 1,
                        "json_error_column": 15,
                        "latency_ms": 2.0,
                        "output_tokens": 20,
                        "finish_reason": "length",
                    },
                )
            assert "Previous output validation failed" in kwargs["user_prompt"]
            return super().generate_json(**kwargs)

    store = _FakeStore()
    provider = FlakyProvider()
    plan, artifact_id = plan_research(
        _spec(), task_id=uuid4(), store=store, provider=provider
    )
    assert artifact_id
    assert provider.calls == 2
    assert [item["artifact_kind"] for item in store.saved] == [
        "research_planning_input",
        "research_planning_invalid_model_output",
        "research_planning_model_output",
        "research_plan",
    ]
    assert store.saved[1]["value"]["raw_content"] == '{"dimensions":'
    assert [item["error_code"] for item in store.finished] == [
        "invalid_structured_response",
        None,
    ]
    assert len(plan.queries) == 8


def test_planner_uses_auditable_deterministic_fallback_after_three_invalid_responses() -> None:
    class BrokenProvider(_FakeProvider):
        def generate_json(self, **_: Any) -> StructuredModelResponse:
            raise ModelProviderError(
                "invalid_structured_response",
                "invalid JSON",
                raw_content='{"dimensions":',
                diagnostics={"json_error_line": 1, "json_error_column": 15},
            )

    store = _FakeStore()
    plan, artifact_id = plan_research(
        _spec(), task_id=uuid4(), store=store, provider=BrokenProvider()
    )
    assert artifact_id
    assert plan.planner_provider == "deterministic_fallback"
    assert plan.planner_model == "template-v1"
    assert len(plan.dimensions) == _spec().minimum_dimensions
    assert all({query.intent for query in dimension.queries} == set(QueryIntent) for dimension in plan.dimensions)
    assert [item["artifact_kind"] for item in store.saved][-2:] == [
        "research_planning_fallback",
        "research_plan",
    ]
    assert [item["error_code"] for item in store.finished] == [
        "invalid_structured_response",
        "invalid_structured_response",
        "invalid_structured_response",
    ]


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


def test_adjacent_document_download_is_not_a_mandatory_intermediate_node() -> None:
    lead = NavigationLead(
        url="https://exchange.example/adjacent-filing.pdf",
        from_url="https://exchange.example/issuer/files",
        hop=1,
        anchor_text="Adjacent filing",
        relation="document_download",
        resource_type="pdf",
        recommended_route="pdf_extract_and_render",
        priority=100,
        dimension_ids=["D01"],
        query_ids=["Q001"],
        intents=[QueryIntent.SUPPORT],
    )
    assert not _navigation_lead_is_obligation(
        lead,
        temporal_audit=TemporalAudit(),
        document_identity_audit=DocumentIdentityAudit(),
    )
    assert _navigation_lead_is_obligation(
        lead,
        temporal_audit=TemporalAudit(),
        document_identity_audit=DocumentIdentityAudit(
            required_document_type="annual_report",
            required_document_acquired=False,
        ),
    )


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


def test_uncovered_dimension_outranks_repeated_official_support_candidate() -> None:
    repeated_official = _PooledCandidate(
        url="https://exchange.example/issuer/another-supporting-file.pdf",
        title="Issuer supporting filing",
        best_rank=1,
        dimension_ids={"D01"},
        intents={QueryIntent.SUPPORT},
        discovery_text="Issuer supporting filing",
    )
    uncovered_independent = _PooledCandidate(
        url="https://independent.example/counter-analysis",
        title="Independent counter-analysis",
        best_rank=8,
        dimension_ids={"D02"},
        intents={QueryIntent.COUNTEREVIDENCE},
        discovery_text="Independent counter-analysis",
    )

    selected = _select_candidates(
        {
            repeated_official.url: repeated_official,
            uncovered_independent.url: uncovered_independent,
        },
        visited=set(),
        selected_pairs={("D01", QueryIntent.SUPPORT)},
        selected_domains={"exchange.example"},
        dimension_keywords={"D01": ["issuer"], "D02": ["counter-analysis"]},
        limit=1,
        preferred_domains={"exchange.example"},
    )

    assert selected == [uncovered_independent]


def test_candidate_budget_is_fair_across_dimensions_before_priority_tiebreaks() -> None:
    repeated_high_priority = _PooledCandidate(
        url="https://official.example/another-document.pdf",
        title="Another official supporting document",
        best_rank=1,
        dimension_ids={"D01"},
        intents={QueryIntent.SUPPORT},
        discovery_text="official supporting document",
        navigation_priority=100,
        navigation_relations={"document_hub"},
    )
    unfetched_dimension = _PooledCandidate(
        url="https://independent.example/market-impact",
        title="Market impact analysis",
        best_rank=20,
        dimension_ids={"D02"},
        intents={QueryIntent.SUPPORT},
        discovery_text="market impact analysis",
    )

    selected = _select_candidates(
        {
            repeated_high_priority.url: repeated_high_priority,
            unfetched_dimension.url: unfetched_dimension,
        },
        visited=set(),
        selected_pairs=set(),
        selected_domains=set(),
        dimension_keywords={"D01": ["official"], "D02": ["market impact"]},
        dimension_fetch_counts={"D01": 5, "D02": 0},
        limit=1,
    )

    assert selected == [unfetched_dimension]


def test_configured_subject_domains_add_deterministic_official_seeds() -> None:
    issuer_dimension = _dimension("Official source", "annual report")
    issuer_dimension["queries"][0]["include_domains"] = ["issuer.example"]
    exchange_dimension = _dimension("Filing", "filing")
    exchange_dimension["queries"][0]["include_domains"] = ["exchange.example"]
    draft = PlannerDraft(
        dimensions=[issuer_dimension, exchange_dimension]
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
    assert pool["https://issuer.example/"].dimension_ids == {"D01"}
    assert pool["https://exchange.example/"].dimension_ids == {"D02"}


def test_unrelated_subject_seed_is_not_attached_to_every_dimension() -> None:
    hynix = _dimension("SK hynix results", "SK hynix")
    cxmt = _dimension("CXMT IPO", "CXMT")
    plan = materialize_plan(
        PlannerDraft(dimensions=[hynix, cxmt]),
        spec=_spec(),
        planner_provider="test",
        planner_model="test",
    )
    spec = _spec().model_copy(
        update={"subject_domains": ["skhynix.com", "cxmt.com"]}
    )
    pool: dict[str, _PooledCandidate] = {}
    candidates = {dimension.id: set() for dimension in plan.dimensions}
    _inject_subject_seeds(
        spec=spec,
        plan=plan,
        pool=pool,
        candidate_urls_by_dimension=candidates,
    )
    assert pool["https://skhynix.com/"].dimension_ids == {"D01"}
    assert pool["https://cxmt.com/"].dimension_ids == {"D02"}


def test_explicit_exchange_identifier_adds_structured_market_history_to_price_dimension() -> None:
    price = _dimension("SK hynix share-price volatility", "000660")
    filing = _dimension("CXMT IPO filing", "CXMT")
    spec = _spec().model_copy(
        update={
            "question": "调查 SK hynix（KRX: 000660）过去12个月股价、峰值、谷值和回撤，并核验 CXMT IPO",
            "as_of": date(2026, 7, 22),
        }
    )
    plan = materialize_plan(
        PlannerDraft(dimensions=[price, filing]),
        spec=spec,
        planner_provider="test",
        planner_model="test",
    )
    pool: dict[str, _PooledCandidate] = {}
    candidates = {dimension.id: set() for dimension in plan.dimensions}
    _inject_market_data_seeds(
        spec=spec,
        plan=plan,
        pool=pool,
        candidate_urls_by_dimension=candidates,
    )
    market = next(iter(pool.values()))
    assert market.url.startswith(
        "https://api.stock.naver.com/chart/domestic/item/000660/day?"
    )
    assert market.dimension_ids == {"D01"}
    assert market.discovery_methods == {"deterministic_market_data_route"}
    assert market.navigation_priority == 99.0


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


def test_krx_disclosure_navigation_prioritizes_newest_acceptance_date() -> None:
    body = """<html><head><meta charset="utf-8"></head><body><table>
      <tr><td>2026-07-22</td><td>SK하이닉스</td><td>
        <a href="#disc" onclick="openDisclsViewer('20260722000829','')">最新公告</a>
      </td></tr>
      <tr><td>2026-03-05</td><td>SK하이닉스</td><td>
        <a href="#disc" onclick="openDisclsViewer('20260305001429','')">历史公告</a>
      </td></tr>
    </table></body></html>""".encode("utf-8")
    _, leads = rank_navigation_links(
        body=body,
        content_type="text/html",
        base_url=(
            "https://kind.krx.co.kr/disclosureSimpleSearch.do?"
            "method=mainDisclosureSearchResult&repIsuSrtCd=A000660"
        ),
        hop=1,
        query_ids=["Q001"],
        dimension_ids=["D01"],
        intents=[QueryIntent.CHANGE_HISTORY],
        topic_keywords=["000660"],
        subject_domains=[],
        temporal_requirement=derive_temporal_requirement("核验 KRX 最新公告"),
        minimum_priority=60,
        limit=10,
    )
    assert "acptNo=20260722000829" in leads[0].url
    assert "2026-07-22" in leads[0].anchor_text
    assert "krx_acceptance_date_recency" in leads[0].reasons


def test_dart_official_report_sections_remain_followable_after_issuer_match() -> None:
    body = """<html><body><script>
      var node1 = {};
      node1['text'] = "III. Financial statements";
      node1['rcpNo'] = "20250319000665";
      node1['dcmNo'] = "10428620";
      node1['eleId'] = "17";
      node1['offset'] = "258553";
      node1['length'] = "3725726";
      node1['dtd'] = "dart4.xsd";
    </script></body></html>""".encode()
    _, leads = rank_navigation_links(
        body=body,
        content_type="text/html; charset=utf-8",
        base_url=(
            "https://dart.fss.or.kr/dsaf001/main.do?"
            "rcpNo=20250319000665"
        ),
        hop=2,
        query_ids=["Q001"],
        dimension_ids=["D01"],
        intents=[QueryIntent.SUPPORT],
        topic_keywords=["SK hynix", "annual report"],
        subject_domains=["skhynix.com"],
        document_identity_terms=["SK hynix annual report"],
        temporal_requirement=derive_temporal_requirement(
            "核验 SK hynix 年报原文"
        ),
        minimum_priority=60,
        limit=10,
    )
    assert len(leads) == 1
    assert leads[0].relation == "official_exchange_disclosure"
    assert leads[0].recommended_route == "safe_http_then_browser"
    assert "/report/viewer.do" in leads[0].url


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


def test_exchange_navigation_rejects_adjacent_issuer_pdf_without_identity_match() -> None:
    body = """<html><head><meta charset='utf-8'></head><body>
    <a href='https://static.sse.com.cn/002170.pdf'>另一公司首次公开发行招股说明书</a>
    <a href='https://static.sse.com.cn/688825.pdf'>长鑫科技首次公开发行招股意向书</a>
    </body></html>""".encode("utf-8")
    _, leads = rank_navigation_links(
        body=body,
        content_type="text/html",
        base_url="https://www.sse.com.cn/listing/ipo/",
        hop=1,
        query_ids=["Q001"],
        dimension_ids=["D01"],
        intents=[QueryIntent.SUPPORT],
        topic_keywords=["IPO", "发行", "招股书"],
        subject_domains=["sse.com.cn"],
        document_identity_terms=["CXMT", "长鑫科技", "长鑫存储"],
        temporal_requirement=derive_temporal_requirement("核验长鑫科技 IPO"),
        minimum_priority=60,
        limit=10,
    )

    assert [lead.url for lead in leads] == ["https://static.sse.com.cn/688825.pdf"]
    assert "requested_document_identity_match" in leads[0].reasons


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
    assert audit.latest_update_checked is False
    assert audit.latest_checked_dimension_ids == ["D01"]
    assert audit.latest_missing_dimension_ids == ["D02"]
    assert audit.latest_update_fresh is False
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


def test_forecast_horizon_range_is_not_promoted_to_milestone_hypotheses() -> None:
    requirement = derive_temporal_requirement(
        "评估 CXMT 对 SK hynix 未来 12—36 个月的潜在冲击"
    )

    assert requirement.target_number is None
    assert hypothesized_milestones(
        "评估 CXMT 对 SK hynix 未来 12—36 个月的潜在冲击",
        requirement,
    ) == []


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


def test_interactive_browser_rule_can_load_authorized_session_without_steps() -> None:
    spec = ResearchRunSpec.model_validate(
        {
            **_spec().model_dump(mode="json"),
            "owner_authorized": True,
            "interactive_browser_rules": [
                {
                    "domain": "x.com",
                    "storage_state_path": "browser-sessions/x.json",
                }
            ],
        }
    )
    assert spec.interactive_browser_rules[0].steps == []


def test_opendart_annual_report_obligation_replaces_a_lower_value_bounded_row() -> None:
    rows = [
        {
            "rcept_no": f"2026072300000{index}",
            "report_nm": f"Current disclosure {index}",
        }
        for index in range(1, 4)
    ]
    rows.append(
        {
            "rcept_no": "20260317000635",
            "report_nm": "\uc0ac\uc5c5\ubcf4\uace0\uc11c (2025.12)",
        }
    )
    selected, promoted = _select_opendart_filing_rows(
        rows,
        limit=3,
        question="Investigate the latest SK hynix annual report and financials",
    )
    assert len(selected) == 3
    assert selected[-1]["rcept_no"] == "20260317000635"
    assert promoted == {"20260317000635"}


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


@pytest.mark.asyncio
async def test_deadline_has_a_second_bound_when_cleanup_ignores_first_cancel() -> None:
    progress = _CandidateProgress()
    first_cancel_seen = asyncio.Event()
    finally_stopped = asyncio.Event()

    async def cancellation_resistant_cleanup() -> None:
        try:
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            first_cancel_seen.set()
            try:
                await asyncio.sleep(1)
            finally:
                finally_stopped.set()

    with pytest.raises(_CandidateDeadlineExceeded) as caught:
        await _await_with_progress_deadlines(
            cancellation_resistant_cleanup(),
            progress=progress,
            idle_seconds=0.2,
            hard_seconds=0.01,
            cancellation_grace_seconds=0.02,
        )
    assert caught.value.code == "candidate_cancellation_stalled"
    assert first_cancel_seen.is_set()
    await asyncio.wait_for(finally_stopped.wait(), timeout=0.2)
    assert any(
        item["phase"] == "candidate_cancellation_stalled"
        for item in progress.events
    )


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
    spec = spec.model_copy(update={"maximum_rounds": 3, "minimum_saturation_rounds": 2})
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
            newly_replayable_sources=0,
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
    assert not second.all_applicable_gates_passed
    assert next(
        gate for gate in second.gates if gate.id == "marginal_information_gain"
    ).status.value == "pending"
    second_decision = decide_stop(
        round_number=2,
        spec=spec,
        coverage=coverage,
        query_attempts=attempts,
        newly_replayable_sources=0,
        remaining_candidate_count=3,
        closure_audit=second,
    )
    assert second_decision.outcome == StopOutcome.CONTINUE

    progress.append(
        ResearchRoundProgress(
            round_number=3,
            newly_replayable_sources=0,
            new_distinct_domains=0,
            new_dimension_intent_pairs=0,
            new_high_value_navigation_leads=0,
            remaining_candidate_count=3,
        )
    )
    third = build_dynamic_stop_audit(
        round_number=3,
        spec=spec,
        plan=plan,
        coverage=coverage,
        evidence_sources=sources,
        temporal_audit=TemporalAudit(),
        document_identity_audit=DocumentIdentityAudit(),
        pending_high_value_navigation_count=0,
        remaining_candidate_count=3,
        round_progress=progress,
        previous_audit=second,
    )
    assert third.all_applicable_gates_passed
    decision = decide_stop(
        round_number=3,
        spec=spec,
        coverage=coverage,
        query_attempts=attempts,
        newly_replayable_sources=0,
        remaining_candidate_count=3,
        closure_audit=third,
    )
    assert decision.outcome == StopOutcome.ACQUISITION_SUFFICIENT


def test_saturation_counts_duplicate_sources_as_zero_material_gain() -> None:
    spec, plan, _, sources, coverage = _closure_ready_inputs()
    spec = spec.model_copy(update={"maximum_rounds": 3, "minimum_saturation_rounds": 2})
    progress = [
        ResearchRoundProgress(
            round_number=2,
            newly_replayable_sources=5,
            remaining_candidate_count=8,
        ),
        ResearchRoundProgress(
            round_number=3,
            newly_replayable_sources=3,
            remaining_candidate_count=5,
        ),
    ]

    audit = build_dynamic_stop_audit(
        round_number=3,
        spec=spec,
        plan=plan,
        coverage=coverage,
        evidence_sources=sources,
        temporal_audit=TemporalAudit(),
        document_identity_audit=DocumentIdentityAudit(),
        pending_high_value_navigation_count=0,
        remaining_candidate_count=5,
        round_progress=progress,
    )

    marginal = next(
        gate for gate in audit.gates if gate.id == "marginal_information_gain"
    )
    assert marginal.status.value == "passed"
    assert marginal.evidence["consecutive_low_gain_rounds_observed"] == 2


def test_official_query_affiliation_cannot_cross_satisfy_another_dimension() -> None:
    spec, plan, _, sources, coverage = _closure_ready_inputs()
    first_dimension_query_ids = [query.id for query in plan.dimensions[0].queries]
    crossed_sources = [
        source.model_copy(update={"query_ids": first_dimension_query_ids})
        if source.dimension_ids == [plan.dimensions[1].id]
        else source
        for source in sources
    ]
    audit = build_dynamic_stop_audit(
        round_number=1,
        spec=spec,
        plan=plan,
        coverage=coverage,
        evidence_sources=crossed_sources,
        temporal_audit=TemporalAudit(),
        document_identity_audit=DocumentIdentityAudit(),
        pending_high_value_navigation_count=0,
        remaining_candidate_count=1,
        round_progress=[ResearchRoundProgress(round_number=1)],
    )
    primary = next(gate for gate in audit.gates if gate.id == "primary_sources")
    assert primary.status.value == "failed"
    assert primary.evidence["missing_dimensions"] == [plan.dimensions[1].id]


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
    assert len(latest_queries) == 2
    assert {query.dimension_id for query in latest_queries} == {"D01", "D02"}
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


def test_planned_current_status_dimension_activates_freshness_without_magic_word() -> None:
    spec = _spec().model_copy(
        update={"question": "Assess the issuer listing process and its market impact."}
    )
    draft = PlannerDraft.model_validate(
        {
            "dimensions": [
                _dimension("Listing status", "issuer listing"),
                _dimension("Impact methodology", "impact method"),
            ]
        }
    )
    plan = materialize_plan(
        draft,
        spec=spec,
        planner_provider="fake",
        planner_model="fake-model",
    )

    latest_dimensions = {
        query.dimension_id
        for query in plan.queries
        if query.temporal_role == "latest_update"
    }
    assert latest_dimensions == {"D01"}

    audit = _build_temporal_audit(
        spec=spec,
        plan=plan,
        query_attempts=[],
        evidence_sources=[],
        block_texts_by_url={},
    )
    assert audit.latest_update_required is True
    assert audit.latest_required_dimension_ids == ["D01"]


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
@pytest.mark.asyncio
async def test_blocking_stage_emits_periodic_heartbeats(monkeypatch) -> None:
    heartbeats: list[dict[str, Any]] = []

    def record_heartbeat(_task_id: UUID, **payload: Any) -> None:
        heartbeats.append(payload)

    def slow_value(*, value: str) -> str:
        import time

        time.sleep(0.04)
        return value

    monkeypatch.setattr(controller_module, "_append_stage_heartbeat", record_heartbeat)
    result = await _to_thread_with_stage_heartbeat(
        slow_value,
        heartbeat_task_id=uuid4(),
        stage="plan",
        heartbeat_seconds=0.01,
        value="done",
    )

    assert result == "done"
    assert heartbeats
    assert heartbeats[0]["stage"] == "plan"
