"""Governed DeepSeek planner for converting a question into testable research dimensions."""

from __future__ import annotations

import hashlib
from copy import deepcopy
from typing import Any, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..acquisition.contracts import SearchVertical, SourceIntent
from ..governance import ModelAccessRequest, ModelDeployment, Sensitivity, decide_model_access
from ..llm import LLMProvider, ModelProviderError
from .contracts import PlannedQuery, QueryIntent, ResearchDimension, ResearchPlan, ResearchRunSpec
from .temporal import (
    derive_temporal_requirement,
    hypothesized_milestones,
    latest_query_text,
    query_checks_latest,
    text_matches_target,
)


SYSTEM_PROMPT = """You are a research planning controller. Convert the user's question into orthogonal,
testable research dimensions and search queries. Return one JSON object only. Do not answer the
question and do not state conclusions. Each dimension must include four distinct searches: support,
counterevidence, limitation, and change_history. Queries should seek full public source documents,
not snippets. Prefer primary/official material for product or policy assertions and independent or
adversarial material for counterevidence. Make dimensions collectively cover definitions, current
facts, boundaries, counterexamples, and time/version changes relevant to the question.
Preserve every named event, exact quantity, ordinal milestone, and date from the question. A newer
event must not replace the requested event: plan both an exact-target search and a latest-update
search so the final evidence can show their chronological relationship.
Research is global. Use the source jurisdiction's native language for primary-source searches and
English or the user's target language for independent coverage when useful. Preserve native entity,
product, regulator, exchange, and document names instead of inventing transliterations. Set an IETF
language tag on every query. A dimension may contain more than one query with the same intent when
that is necessary for distinct source languages or source roles.
"""


_PRIMARY_ROLE_MARKERS = (
    "official",
    "primary",
    "filing",
    "regulator",
    "regulatory",
    "exchange",
    "government",
    "官方",
    "一手",
    "监管",
    "交易所",
    "公告",
)


def _requires_primary_query(dimension: "DraftDimension") -> bool:
    roles = " ".join(dimension.required_source_roles).casefold()
    return any(marker in roles for marker in _PRIMARY_ROLE_MARKERS)


def _dimension_requires_latest(dimension: "DraftDimension") -> bool:
    corpus = " ".join(
        [dimension.label, dimension.research_goal, *dimension.keywords]
    ).casefold()
    explicit_latest = any(
        marker in corpus
        for marker in (
            "latest", "current", "as of", "status", "timeline", "recent",
            "listing", "listed", "ipo", "issuance", "approval", "verify",
            "最新", "当前", "现状", "状态", "进展", "时间线", "近期",
            "上市", "发行", "审批", "审核", "核实", "确认", "进程",
        )
    )
    methodology_only = any(
        marker in corpus
        for marker in (
            "definition", "methodology", "measurement", "benchmark definition",
            "定义", "方法论", "度量方法", "口径定义",
        )
    )
    return explicit_latest and not methodology_only


class DraftQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: QueryIntent
    text: str = Field(min_length=3, max_length=400)
    language: str | None = Field(
        default=None,
        min_length=2,
        max_length=35,
        pattern=r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$",
    )
    source_intent: str = Field(default="general")
    include_domains: list[str] = Field(default_factory=list)
    exclude_domains: list[str] = Field(default_factory=list)


class DraftDimension(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=2, max_length=100)
    research_goal: str = Field(min_length=8, max_length=500)
    keywords: list[str] = Field(min_length=2, max_length=12)
    required_source_roles: list[str] = Field(min_length=1, max_length=8)
    importance: str
    queries: list[DraftQuery] = Field(min_length=4, max_length=8)


class PlannerDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dimensions: list[DraftDimension] = Field(min_length=2, max_length=8)


class PlannerStore(Protocol):
    def save_json(self, **kwargs: Any) -> tuple[UUID, str, str]: ...
    def start_model_run(self, **kwargs: Any) -> UUID: ...
    def finish_model_run(self, **kwargs: Any) -> None: ...
    def append_event(self, task_id: UUID, event_type: str, actor_id: str, payload: dict[str, Any]) -> None: ...


def normalize_planner_payload(value: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Repair provider formatting aliases without changing research meaning or query text."""

    normalized = deepcopy(value)
    repairs: list[str] = []
    dimensions = normalized.get("dimensions", [])
    if not isinstance(dimensions, list):
        return normalized, repairs
    for dimension_index, dimension in enumerate(dimensions):
        if not isinstance(dimension, dict):
            continue
        for field in ("keywords", "required_source_roles"):
            field_value = dimension.get(field)
            if isinstance(field_value, str):
                dimension[field] = [item.strip() for item in field_value.split(",") if item.strip()]
                repairs.append(f"dimensions.{dimension_index}.{field}:comma_string_to_list")
        queries = dimension.get("queries", [])
        if not isinstance(queries, list):
            continue
        for query_index, query in enumerate(queries):
            if not isinstance(query, dict):
                continue
            for field in ("include_domains", "exclude_domains"):
                field_value = query.get(field)
                if isinstance(field_value, str):
                    query[field] = [item.strip() for item in field_value.split(",") if item.strip()]
                    repairs.append(
                        f"dimensions.{dimension_index}.queries.{query_index}.{field}:comma_string_to_list"
                    )
    return normalized, repairs


def build_user_prompt(spec: ResearchRunSpec, validation_feedback: str | None = None) -> str:
    feedback = f"\nPrevious output validation failed: {validation_feedback}\n" if validation_feedback else ""
    configured_domains = ", ".join(spec.subject_domains) or "none"
    return f"""Plan research for this question as of {spec.as_of.isoformat()} in {spec.language}:
{spec.question}

Return exactly one object with a dimensions array containing {spec.minimum_dimensions} to
{spec.maximum_dimensions} dimensions. Each dimension must contain exactly these fields: label,
research_goal, keywords, required_source_roles, importance, queries. importance must be critical,
high, or medium. Each query must contain exactly: intent, text, language, source_intent, include_domains,
exclude_domains. intent must be support, counterevidence, limitation, or change_history.
source_intent must be official, filing, paper, news, community, counterevidence, or general.
language must be an IETF language tag for the actual query text. For subjects outside the target
language's jurisdiction, include native-language primary-source queries and English or target-
language independent queries where they add coverage. Repeating an intent is allowed only when the
source language or source role is materially different.
Configured official/subject domains: {configured_domains}. Put a configured domain in
include_domains only for the dimension and entity it can actually evidence. Regulatory and exchange
domains belong on filing/status/market-data queries, issuer domains belong on that issuer's own
results or statements, and one entity's domain must never be copied to unrelated dimensions.
Do not include findings, an answer, or citations. Keep all query texts unique.{feedback}"""


def materialize_plan(
    draft: PlannerDraft,
    *,
    spec: ResearchRunSpec,
    planner_provider: str,
    planner_model: str,
) -> ResearchPlan:
    dimensions: list[ResearchDimension] = []
    next_query = 1
    temporal = derive_temporal_requirement(spec.question, spec.temporal_target_terms)
    latest_question = query_checks_latest(spec.question)
    milestone_hypotheses = hypothesized_milestones(spec.question, temporal)
    visual_markers = (
        "image", "images", "photo", "photos", "picture", "screenshot", "diagram",
        "\u56fe\u7247", "\u56fe\u50cf", "\u7167\u7247", "\u622a\u56fe", "\u793a\u610f\u56fe", "\u6d77\u62a5",
    )
    visual_question = any(marker in spec.question.casefold() for marker in visual_markers)
    for dimension_index, draft_dimension in enumerate(draft.dimensions, start=1):
        if _requires_primary_query(draft_dimension) and not any(
            query.source_intent in {SourceIntent.OFFICIAL.value, SourceIntent.FILING.value}
            or (
                query.intent == QueryIntent.SUPPORT
                and query.source_intent == SourceIntent.GENERAL.value
                and bool(query.include_domains)
            )
            for query in draft_dimension.queries
        ):
            raise ValueError(
                f"dimension {dimension_index} requires an official/primary source role "
                "but has no official or filing query"
            )
        dimension_id = f"D{dimension_index:02d}"
        queries: list[PlannedQuery] = []
        for draft_query in draft_dimension.queries:
            query_text = draft_query.text
            temporal_role = "none"
            if dimension_index == 1 and temporal.active and draft_query.intent == QueryIntent.SUPPORT:
                temporal_role = "target_event"
                if not text_matches_target(query_text, temporal):
                    query_text = f'"{temporal.target_terms[0]}" {query_text}'
            if draft_query.intent == QueryIntent.CHANGE_HISTORY and (
                latest_question
                or (
                    spec.require_latest_update_check
                    and _dimension_requires_latest(draft_dimension)
                )
            ):
                temporal_role = "latest_update"
                latest_text = (
                    latest_query_text(temporal, spec.as_of)
                    if dimension_index == 1 and temporal.active
                    else f"latest current update as of {spec.as_of.isoformat()}"
                )
                if latest_text.casefold() not in query_text.casefold():
                    query_text = f"{latest_text} {query_text}"
                if dimension_index == 1:
                    intermediate_terms = [
                        f'"{value}{temporal.unit or ""}"'
                        for value in milestone_hypotheses
                        if value != temporal.target_number and str(value) not in query_text
                    ]
                    if temporal.active and intermediate_terms:
                        # These are hypotheses to verify, not presumed facts.
                        query_text = f"{' '.join(intermediate_terms)} {query_text}"
            queries.append(
                PlannedQuery(
                    id=f"Q{next_query:03d}",
                    dimension_id=dimension_id,
                    intent=draft_query.intent,
                    text=query_text[:400],
                    language=draft_query.language or spec.language,
                    source_intent=draft_query.source_intent,
                    search_vertical=(
                        SearchVertical.IMAGES
                        if visual_question and dimension_index == 1 and draft_query.intent == QueryIntent.SUPPORT
                        else SearchVertical.NEWS
                        if draft_query.source_intent == SourceIntent.NEWS.value
                        else SearchVertical.WEB
                    ),
                    include_domains=draft_query.include_domains,
                    exclude_domains=draft_query.exclude_domains,
                    temporal_role=temporal_role,
                )
            )
            next_query += 1
        keywords = list(draft_dimension.keywords)
        if dimension_index == 1 and temporal.active:
            keywords = list(dict.fromkeys([*temporal.target_terms, *keywords]))[:12]
        dimensions.append(
            ResearchDimension(
                id=dimension_id,
                label=draft_dimension.label,
                research_goal=draft_dimension.research_goal,
                keywords=keywords,
                required_source_roles=draft_dimension.required_source_roles,
                importance=draft_dimension.importance,
                queries=queries,
            )
        )
    plan = ResearchPlan(
        question=spec.question,
        as_of=spec.as_of,
        language=spec.language,
        dimensions=dimensions,
        planner_provider=planner_provider,
        planner_model=planner_model,
    )
    if len(plan.dimensions) < spec.minimum_dimensions or len(plan.dimensions) > spec.maximum_dimensions:
        raise ValueError("planner returned a dimension count outside the requested bounds")
    if len(plan.queries) > spec.maximum_queries:
        raise ValueError("planner returned more queries than the run cap")
    return plan


def deterministic_fallback_plan(spec: ResearchRunSpec) -> ResearchPlan:
    """Build a bounded, auditable plan when the model planner is unavailable or invalid.

    The templates describe questions to verify; they deliberately contain no findings.  This
    keeps acquisition alive without converting model guesses into facts.
    """

    zh = spec.language.casefold().startswith("zh")
    templates = (
        (
            "主体、口径与事件状态" if zh else "Entities, definitions, and event status",
            "核验问题中的主体、标识、隐含口径以及条件性或最新事件的真实状态。"
            if zh else "Verify entities, identifiers, implicit definitions, and the actual state of conditional or current events.",
            ["主体核验", "事件状态"] if zh else ["entity verification", "event status"],
            ["official", "filing"],
        ),
        (
            "核心事实与量化基线" if zh else "Core facts and quantitative baseline",
            "取得可复核的原始数据或完整文件，建立问题所需的数量、日期与比较基线。"
            if zh else "Acquire replayable source data or full documents for quantities, dates, and comparison baselines.",
            ["原始数据", "量化基线"] if zh else ["source data", "quantitative baseline"],
            ["official", "independent"],
        ),
        (
            "原因、机制与替代解释" if zh else "Drivers, mechanisms, and alternatives",
            "检验候选原因与作用机制，并主动寻找可以解释同一现象的替代因素。"
            if zh else "Test proposed drivers and mechanisms against alternative explanations of the same observation.",
            ["作用机制", "替代解释"] if zh else ["causal mechanism", "alternative explanation"],
            ["primary", "independent"],
        ),
        (
            "边界、限制与反证" if zh else "Boundaries, limitations, and counterevidence",
            "寻找结论不成立的条件、口径限制、相反证据和未覆盖样本。"
            if zh else "Find conditions where the thesis fails, definition limits, contrary evidence, and omitted samples.",
            ["限制条件", "反证"] if zh else ["limitations", "counterevidence"],
            ["independent", "counterevidence"],
        ),
        (
            "时间线、版本与最新进展" if zh else "Timeline, versions, and latest update",
            "还原历史变化并核验截至指定日期的最新官方或一手进展，避免旧状态覆盖新状态。"
            if zh else "Reconstruct changes and verify the latest primary status as of the requested date.",
            ["时间线", "最新进展"] if zh else ["change history", "latest update"],
            ["official", "news"],
        ),
        (
            "影响路径与情景" if zh else "Impact pathways and scenarios",
            "区分已观察影响、条件性影响与未来情景，列出传导路径和可验证触发条件。"
            if zh else "Separate observed effects, conditional effects, and future scenarios with testable triggers.",
            ["影响路径", "情景条件"] if zh else ["impact pathway", "scenario conditions"],
            ["primary", "independent"],
        ),
        (
            "独立交叉验证" if zh else "Independent cross-validation",
            "用与主体无隶属关系的来源交叉验证关键事实、数字和时间点。"
            if zh else "Cross-check key facts, quantities, and dates with sources independent of the subject.",
            ["交叉验证", "独立来源"] if zh else ["cross-validation", "independent source"],
            ["independent", "news"],
        ),
        (
            "证据缺口与可证伪条件" if zh else "Evidence gaps and falsification",
            "明确仍缺失的原文、数据和冲突，并设计能够推翻当前假设的检索。"
            if zh else "Identify missing originals, data, and conflicts, then search for evidence that could falsify current hypotheses.",
            ["证据缺口", "可证伪"] if zh else ["evidence gap", "falsification"],
            ["primary", "counterevidence"],
        ),
    )
    dimension_count = min(spec.maximum_dimensions, max(spec.minimum_dimensions, 2))
    question = " ".join(spec.question.split())[:220]
    draft_dimensions: list[DraftDimension] = []
    for index, (label, goal, keywords, roles) in enumerate(templates[:dimension_count], start=1):
        if zh:
            texts = {
                QueryIntent.SUPPORT: f"{question} {label} 官方 一手 原文 完整文件",
                QueryIntent.COUNTEREVIDENCE: f"{question} {label} 反证 相反结果 独立来源",
                QueryIntent.LIMITATION: f"{question} {label} 限制 条件 口径 风险",
                QueryIntent.CHANGE_HISTORY: f"{question} {label} 历史 变更 最新 截至 {spec.as_of.isoformat()}",
            }
        else:
            texts = {
                QueryIntent.SUPPORT: f"{question} {label} official primary full source",
                QueryIntent.COUNTEREVIDENCE: f"{question} {label} counterevidence contrary independent",
                QueryIntent.LIMITATION: f"{question} {label} limitations conditions definitions risks",
                QueryIntent.CHANGE_HISTORY: f"{question} {label} history changes latest as of {spec.as_of.isoformat()}",
            }
        intents = (
            (QueryIntent.SUPPORT, SourceIntent.OFFICIAL),
            (QueryIntent.COUNTEREVIDENCE, SourceIntent.COUNTEREVIDENCE),
            (QueryIntent.LIMITATION, SourceIntent.GENERAL),
            (QueryIntent.CHANGE_HISTORY, SourceIntent.NEWS),
        )
        draft_dimensions.append(
            DraftDimension(
                label=label,
                research_goal=goal,
                keywords=keywords,
                required_source_roles=roles,
                importance="critical" if index <= 2 else "high" if index <= 6 else "medium",
                queries=[
                    DraftQuery(intent=intent, text=texts[intent][:400], source_intent=source_intent.value)
                    for intent, source_intent in intents
                ],
            )
        )
    return materialize_plan(
        PlannerDraft(dimensions=draft_dimensions),
        spec=spec,
        planner_provider="deterministic_fallback",
        planner_model="template-v1",
    )


def plan_research(
    spec: ResearchRunSpec,
    *,
    task_id: UUID,
    store: PlannerStore,
    provider: LLMProvider,
) -> tuple[ResearchPlan, UUID]:
    decision = decide_model_access(
        ModelAccessRequest(
            sensitivity=Sensitivity(spec.sensitivity),
            deployment=ModelDeployment.REMOTE_SHARED,
            sends_raw_content=True,
            task_owner_authorized=spec.owner_authorized,
            data_minimized=True,
        )
    )
    if not decision.allowed:
        raise PermissionError(f"model access denied: {decision.reason_code}")
    prompt_hash = hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest()
    input_artifact_id, _, _ = store.save_json(
        task_id=task_id,
        artifact_kind="research_planning_input",
        filename="research-planning-input.json",
        value={
            "schema_version": "0.1.0",
            "question": spec.question,
            "as_of": spec.as_of,
            "language": spec.language,
            "dimension_bounds": [spec.minimum_dimensions, spec.maximum_dimensions],
            "maximum_queries": spec.maximum_queries,
            "configured_subject_domains": spec.subject_domains,
            "prompt_template_sha256": prompt_hash,
        },
        sensitivity=spec.sensitivity,
    )
    feedback: str | None = None
    last_error: Exception | None = None
    recoverable_provider_codes = {
        "invalid_structured_response",
        "invalid_response_shape",
        "transport_error",
    }
    for attempt in range(1, 4):
        model_run_id = store.start_model_run(
            task_id=task_id,
            provider=provider.name,
            model=provider.model,
            purpose="research_question_decomposition",
            prompt_template_sha256=prompt_hash,
            input_artifact_ids=[input_artifact_id],
            raw_sensitive_data_sent=spec.sensitivity != "public",
            policy_decision=decision.model_dump(mode="json"),
            request_metadata={
                "attempt": attempt,
                "response_format": "json_object",
                "thinking_enabled": getattr(provider, "thinking_enabled", False),
                "reasoning_effort": getattr(provider, "reasoning_effort", None),
            },
        )
        response = None
        output_artifact_id: UUID | None = None
        normalization_artifact_id: UUID | None = None
        repairs: list[str] = []
        try:
            response = provider.generate_json(
                system_prompt=SYSTEM_PROMPT,
                user_prompt=build_user_prompt(spec, feedback),
                max_tokens=8000,
            )
            output_artifact_id, _, _ = store.save_json(
                task_id=task_id,
                artifact_kind="research_planning_model_output",
                filename=f"research-planning-output-attempt-{attempt}.json",
                value=response.content,
                sensitivity=spec.sensitivity,
                parent_artifact_id=input_artifact_id,
            )
            normalized_content, payload_repairs = normalize_planner_payload(response.content)
            repairs = [*response.structured_response_repairs, *payload_repairs]
            if repairs:
                normalization_artifact_id, _, _ = store.save_json(
                    task_id=task_id,
                    artifact_kind="research_planning_normalization",
                    filename=f"research-planning-normalization-attempt-{attempt}.json",
                    value={
                        "schema_version": "0.1.0",
                        "repairs": repairs,
                        "normalized_payload": normalized_content,
                    },
                    sensitivity=spec.sensitivity,
                    parent_artifact_id=output_artifact_id,
                )
            draft = PlannerDraft.model_validate(normalized_content)
            plan = materialize_plan(
                draft,
                spec=spec,
                planner_provider=provider.name,
                planner_model=response.model,
            )
        except (ValidationError, ValueError) as error:
            last_error = error
            feedback = str(error)[:1800]
            store.finish_model_run(
                task_id=task_id,
                model_run_id=model_run_id,
                output_artifact_id=output_artifact_id,
                latency_ms=response.latency_ms if response else None,
                input_tokens=response.input_tokens if response else None,
                prompt_cache_hit_tokens=response.prompt_cache_hit_tokens if response else None,
                prompt_cache_miss_tokens=response.prompt_cache_miss_tokens if response else None,
                output_tokens=response.output_tokens if response else None,
                total_tokens=response.total_tokens if response else None,
                estimated_cost=None,
                cost_currency=None,
                cost_basis=None,
                error_code="invalid_research_plan",
            )
            continue
        except ModelProviderError as error:
            last_error = error
            diagnostics = error.diagnostics or {}
            will_retry = attempt < 3 and error.code in recoverable_provider_codes
            invalid_output_artifact_id: UUID | None = None
            if error.raw_content is not None:
                invalid_output_artifact_id, _, _ = store.save_json(
                    task_id=task_id,
                    artifact_kind="research_planning_invalid_model_output",
                    filename=f"research-planning-invalid-attempt-{attempt}.json",
                    value={
                        "schema_version": "0.1.0",
                        "attempt": attempt,
                        "error_code": error.code,
                        "diagnostics": diagnostics,
                        "raw_content": error.raw_content,
                        "will_retry": will_retry,
                    },
                    sensitivity=spec.sensitivity,
                    parent_artifact_id=input_artifact_id,
                )
            store.finish_model_run(
                task_id=task_id,
                model_run_id=model_run_id,
                output_artifact_id=invalid_output_artifact_id,
                latency_ms=diagnostics.get("latency_ms"),
                input_tokens=diagnostics.get("input_tokens"),
                prompt_cache_hit_tokens=diagnostics.get("prompt_cache_hit_tokens"),
                prompt_cache_miss_tokens=diagnostics.get("prompt_cache_miss_tokens"),
                output_tokens=diagnostics.get("output_tokens"),
                total_tokens=diagnostics.get("total_tokens"),
                estimated_cost=None,
                cost_currency=None,
                cost_basis=None,
                error_code=error.code,
            )
            store.append_event(
                task_id,
                "research.plan.model_failed",
                "research-controller",
                {
                    "attempt": attempt,
                    "error_code": error.code,
                    "will_retry": will_retry,
                    "invalid_output_artifact_id": (
                        str(invalid_output_artifact_id) if invalid_output_artifact_id else None
                    ),
                    "json_error_line": diagnostics.get("json_error_line"),
                    "json_error_column": diagnostics.get("json_error_column"),
                },
            )
            if will_retry:
                location = ""
                if diagnostics.get("json_error_line") is not None:
                    location = (
                        f" at line {diagnostics['json_error_line']}"
                        f", column {diagnostics.get('json_error_column')}"
                    )
                feedback = (
                    f"The previous provider response was invalid JSON{location}. "
                    "Return one complete valid JSON object only, with concise field values and no markdown fences."
                )
                continue
            break
        else:
            store.finish_model_run(
                task_id=task_id,
                model_run_id=model_run_id,
                output_artifact_id=output_artifact_id,
                latency_ms=response.latency_ms,
                input_tokens=response.input_tokens,
                prompt_cache_hit_tokens=response.prompt_cache_hit_tokens,
                prompt_cache_miss_tokens=response.prompt_cache_miss_tokens,
                output_tokens=response.output_tokens,
                total_tokens=response.total_tokens,
                estimated_cost=None,
                cost_currency=None,
                cost_basis=None,
                error_code=None,
            )
            plan_artifact_id, _, _ = store.save_json(
                task_id=task_id,
                artifact_kind="research_plan",
                filename="research-plan.json",
                value=plan.model_dump(mode="json"),
                sensitivity=spec.sensitivity,
                parent_artifact_id=normalization_artifact_id or output_artifact_id,
            )
            store.append_event(
                task_id,
                "research.plan.completed",
                "research-controller",
                {
                    "plan_id": str(plan.plan_id),
                    "dimension_count": len(plan.dimensions),
                    "query_count": len(plan.queries),
                    "artifact_id": str(plan_artifact_id),
                    "normalizations": repairs,
                },
            )
            return plan, plan_artifact_id
    assert last_error is not None
    plan = deterministic_fallback_plan(spec)
    fallback_id, _, _ = store.save_json(
        task_id=task_id,
        artifact_kind="research_planning_fallback",
        filename="research-planning-fallback.json",
        value={
            "schema_version": "0.1.0",
            "reason": str(last_error)[:1800],
            "failed_provider": provider.name,
            "failed_model": provider.model,
            "strategy": "deterministic_template_v1",
            "plan": plan.model_dump(mode="json"),
        },
        sensitivity=spec.sensitivity,
        parent_artifact_id=input_artifact_id,
    )
    plan_artifact_id, _, _ = store.save_json(
        task_id=task_id,
        artifact_kind="research_plan",
        filename="research-plan.json",
        value=plan.model_dump(mode="json"),
        sensitivity=spec.sensitivity,
        parent_artifact_id=fallback_id,
    )
    store.append_event(
        task_id,
        "research.plan.deterministic_fallback",
        "research-controller",
        {
            "failed_provider": provider.name,
            "failed_model": provider.model,
            "dimension_count": len(plan.dimensions),
            "query_count": len(plan.queries),
            "fallback_artifact_id": str(fallback_id),
            "plan_artifact_id": str(plan_artifact_id),
        },
    )
    return plan, plan_artifact_id
