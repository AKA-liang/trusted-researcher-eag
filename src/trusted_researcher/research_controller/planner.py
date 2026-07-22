"""Governed DeepSeek planner for converting a question into testable research dimensions."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from typing import Any, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..acquisition.contracts import SearchVertical, SourceIntent
from ..governance import ModelAccessRequest, ModelDeployment, Sensitivity, decide_model_access
from ..llm import LLMProvider, ModelProviderError
from ..task_store import TaskStore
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
"""


class DraftQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: QueryIntent
    text: str = Field(min_length=3, max_length=400)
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
    return f"""Plan research for this question as of {spec.as_of.isoformat()} in {spec.language}:
{spec.question}

Return exactly one object with a dimensions array containing {spec.minimum_dimensions} to
{spec.maximum_dimensions} dimensions. Each dimension must contain exactly these fields: label,
research_goal, keywords, required_source_roles, importance, queries. importance must be critical,
high, or medium. Each query must contain exactly: intent, text, source_intent, include_domains,
exclude_domains. intent must be support, counterevidence, limitation, or change_history.
source_intent must be official, filing, paper, news, community, counterevidence, or general.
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
        dimension_id = f"D{dimension_index:02d}"
        queries: list[PlannedQuery] = []
        seen_intents: set[QueryIntent] = set()
        for draft_query in draft_dimension.queries:
            if draft_query.intent in seen_intents:
                continue
            seen_intents.add(draft_query.intent)
            query_text = draft_query.text
            temporal_role = "none"
            if dimension_index == 1 and (temporal.active or latest_question):
                if temporal.active and draft_query.intent == QueryIntent.SUPPORT:
                    temporal_role = "target_event"
                    if not text_matches_target(query_text, temporal):
                        query_text = f'"{temporal.target_terms[0]}" {query_text}'
                elif draft_query.intent == QueryIntent.CHANGE_HISTORY:
                    temporal_role = "latest_update"
                    latest_text = (
                        latest_query_text(temporal, spec.as_of)
                        if temporal.active
                        else f"latest current update as of {spec.as_of.isoformat()}"
                    )
                    if latest_text.casefold() not in query_text.casefold():
                        query_text = f"{latest_text} {query_text}"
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
            "prompt_template_sha256": prompt_hash,
        },
        sensitivity=spec.sensitivity,
    )
    feedback: str | None = None
    last_error: Exception | None = None
    for attempt in range(1, 3):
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
                max_tokens=5000,
            )
            output_artifact_id, _, _ = store.save_json(
                task_id=task_id,
                artifact_kind="research_planning_model_output",
                filename=f"research-planning-output-attempt-{attempt}.json",
                value=response.content,
                sensitivity=spec.sensitivity,
                parent_artifact_id=input_artifact_id,
            )
            normalized_content, repairs = normalize_planner_payload(response.content)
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
            store.finish_model_run(
                task_id=task_id,
                model_run_id=model_run_id,
                output_artifact_id=None,
                latency_ms=None,
                input_tokens=None,
                prompt_cache_hit_tokens=None,
                prompt_cache_miss_tokens=None,
                output_tokens=None,
                total_tokens=None,
                estimated_cost=None,
                cost_currency=None,
                cost_basis=None,
                error_code=error.code,
            )
            raise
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
    raise ValueError(f"research planner failed validation twice: {last_error}")
