"""Auditable research intake: raw question -> disclosed scope card -> run spec."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ..governance import ModelAccessRequest, ModelDeployment, Sensitivity, decide_model_access
from ..llm import LLMProvider, ModelProviderError
from .contracts import ResearchRunSpec


SYSTEM_PROMPT = """You are the research intake controller. Convert one raw user question into an
auditable scope card, not an answer. Resolve colloquial entity names to a selected default only
when confidence is high enough to continue, list alternatives, and mark every selection as pending
verification. Never turn a conditional, future, planned, rumored, proposed, or requested event into
an accomplished fact. Preserve the original user wording and dates. Make the normalized research
question explicitly require verification of entity identity, event status, timeframe, and causal
claims. Material ambiguity may require confirmation; ordinary high-confidence defaults should be
visible but non-blocking. Return one JSON object only and do not include findings or citations.
"""


class IntakeEntity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mention: str = Field(min_length=1, max_length=120)
    selected_name: str = Field(min_length=1, max_length=200)
    entity_type: str = Field(min_length=2, max_length=80)
    identifiers: dict[str, str] = Field(default_factory=dict)
    aliases: list[str] = Field(default_factory=list, max_length=12)
    candidate_official_domains: list[str] = Field(default_factory=list, max_length=8)
    confidence: float = Field(ge=0, le=1)
    resolution_status: Literal["assumed_pending_verification", "user_explicit", "unresolved"]
    alternatives: list[str] = Field(default_factory=list, max_length=8)
    rationale: str = Field(min_length=3, max_length=500)

    @field_validator("candidate_official_domains")
    @classmethod
    def normalize_domains(cls, values: list[str]) -> list[str]:
        return sorted(
            {
                value.strip().casefold().removeprefix("www.").strip("./")
                for value in values
                if value.strip()
            }
        )


class IntakeTimeScope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    as_of: date
    lookback_start: date | None = None
    lookback_description: str = Field(min_length=2, max_length=300)
    forecast_horizon_months: int | None = Field(default=None, ge=1, le=120)
    rationale: str = Field(min_length=3, max_length=500)


class IntakeFocus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=2, max_length=100)
    objective: str = Field(min_length=8, max_length=500)
    importance: Literal["critical", "high", "medium"]
    source_needs: list[str] = Field(min_length=1, max_length=8)


class IntakeAssumption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    statement: str = Field(min_length=3, max_length=500)
    basis: str = Field(min_length=3, max_length=500)
    materiality: Literal["critical", "high", "medium", "low"]
    must_verify: bool = True
    requires_confirmation: bool = False


class IntakeAmbiguity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=3, max_length=500)
    options: list[str] = Field(min_length=2, max_length=8)
    selected_default: str | None = Field(default=None, max_length=300)
    materiality: Literal["critical", "high", "medium", "low"]
    blocking: bool
    resolvable_by_research: bool = False
    rationale: str = Field(min_length=3, max_length=500)


class ConditionedEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mention: str = Field(min_length=2, max_length=200)
    classification: Literal["conditional", "future", "planned", "rumored", "proposed", "unknown_status"]
    evidence_status: Literal["unverified"] = "unverified"
    research_requirement: str = Field(min_length=8, max_length=500)


class IntakeDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=3, max_length=200)
    normalized_question: str = Field(min_length=10, max_length=2000)
    entities: list[IntakeEntity] = Field(min_length=1, max_length=12)
    time_scope: IntakeTimeScope
    focus_areas: list[IntakeFocus] = Field(min_length=2, max_length=8)
    assumptions: list[IntakeAssumption] = Field(default_factory=list, max_length=20)
    ambiguities: list[IntakeAmbiguity] = Field(default_factory=list, max_length=12)
    conditioned_events: list[ConditionedEvent] = Field(default_factory=list, max_length=12)


class ResearchScopeCard(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.1.0"] = "0.1.0"
    original_question: str
    normalized_question: str
    title: str
    as_of: date
    language: str
    entities: list[IntakeEntity]
    time_scope: IntakeTimeScope
    focus_areas: list[IntakeFocus]
    assumptions: list[IntakeAssumption]
    ambiguities: list[IntakeAmbiguity]
    conditioned_events: list[ConditionedEvent]
    status: Literal["ready", "ready_with_disclosed_assumptions", "needs_confirmation"]
    safe_to_proceed: bool
    confirmation_reasons: list[str] = Field(default_factory=list)
    scope_decisions: list[str] = Field(default_factory=list)
    provider: str
    model: str
    response_repairs: list[str] = Field(default_factory=list)
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class IntakeStore(Protocol):
    def save_json(self, **kwargs: Any) -> tuple[UUID, str, str]: ...
    def start_model_run(self, **kwargs: Any) -> UUID: ...
    def finish_model_run(self, **kwargs: Any) -> None: ...
    def append_event(self, task_id: UUID, event_type: str, actor_id: str, payload: dict[str, Any]) -> None: ...


_LIST_SEPARATOR = re.compile(r"\s*(?:,|，|、|;|；|\n)\s*")
_SCOPE_PLACEHOLDER = re.compile(r"\[([^\[\]]{1,80})\]")


def _as_string_list(value: Any) -> list[str] | Any:
    if isinstance(value, str):
        return [item for item in _LIST_SEPARATOR.split(value) if item]
    return value


def _enum_level(value: Any, *, allow_critical: bool = True) -> str | Any:
    if not isinstance(value, str):
        return value
    normalized = value.strip().casefold()
    if allow_critical and any(token in normalized for token in ("critical", "关键", "核心", "至关")):
        return "critical"
    if normalized.startswith(("high", "高")) or any(
        token in normalized for token in ("触发条件", "直接影响", "重要")
    ):
        return "high"
    if normalized.startswith(("medium", "中")):
        return "medium"
    if normalized.startswith(("low", "低")):
        return "low"
    return "high"


def normalize_intake_payload(value: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Normalize common provider aliases without changing prose or selected entities."""

    normalized = deepcopy(value)
    repairs: list[str] = []
    entities = normalized.get("entities")
    if isinstance(entities, list):
        for index, entity in enumerate(entities):
            if not isinstance(entity, dict):
                continue
            identifiers = entity.get("identifiers")
            if isinstance(identifiers, list):
                parsed: dict[str, str] = {}
                for item_index, item in enumerate(identifiers, start=1):
                    if not isinstance(item, str) or not item.strip():
                        continue
                    parts = re.split(r"\s*[:：]\s*", item.strip(), maxsplit=1)
                    if len(parts) == 2 and all(parts):
                        parsed[parts[0]] = parts[1]
                    else:
                        parsed[f"identifier_{item_index}"] = item.strip()
                entity["identifiers"] = parsed
                repairs.append(f"entities.{index}.identifiers:list_to_dict")
            elif isinstance(identifiers, dict):
                cleaned_identifiers = {
                    str(key): str(item).strip()
                    for key, item in identifiers.items()
                    if item is not None and str(item).strip()
                }
                if cleaned_identifiers != identifiers:
                    entity["identifiers"] = cleaned_identifiers
                    repairs.append(f"entities.{index}.identifiers:drop_null_or_stringify")
            confidence = entity.get("confidence")
            if isinstance(confidence, str):
                confidence_map = {
                    "very high": 0.95,
                    "very_high": 0.95,
                    "high": 0.85,
                    "medium": 0.65,
                    "low": 0.4,
                    "高": 0.85,
                    "中": 0.65,
                    "低": 0.4,
                }
                mapped = confidence_map.get(confidence.strip().casefold())
                if mapped is not None:
                    entity["confidence"] = mapped
                    repairs.append(f"entities.{index}.confidence:label_to_score")
            for field in ("aliases", "candidate_official_domains", "alternatives"):
                field_value = entity.get(field)
                converted = _as_string_list(field_value)
                if converted is not field_value:
                    entity[field] = converted
                    repairs.append(f"entities.{index}.{field}:string_to_list")
    focus_areas = normalized.get("focus_areas")
    if isinstance(focus_areas, list):
        for index, focus in enumerate(focus_areas):
            if not isinstance(focus, dict):
                continue
            original = focus.get("importance")
            mapped = _enum_level(original, allow_critical=True)
            if mapped != original:
                focus["importance"] = mapped
                repairs.append(f"focus_areas.{index}.importance:description_to_enum")
            source_needs = focus.get("source_needs")
            converted = _as_string_list(source_needs)
            if converted is not source_needs:
                focus["source_needs"] = converted
                repairs.append(f"focus_areas.{index}.source_needs:string_to_list")
    for collection_name in ("assumptions", "ambiguities"):
        collection = normalized.get(collection_name)
        if not isinstance(collection, list):
            continue
        for index, item in enumerate(collection):
            if not isinstance(item, dict):
                continue
            original = item.get("materiality")
            mapped = _enum_level(original, allow_critical=True)
            if mapped != original:
                item["materiality"] = mapped
                repairs.append(f"{collection_name}.{index}.materiality:description_to_enum")
            if collection_name == "ambiguities":
                options = item.get("options")
                converted = _as_string_list(options)
                if converted is not options:
                    item["options"] = converted
                    repairs.append(f"ambiguities.{index}.options:string_to_list")
                effective_options = item.get("options")
                selected_default = item.get("selected_default")
                if (
                    isinstance(effective_options, list)
                    and isinstance(selected_default, str)
                    and selected_default.strip()
                    and selected_default not in effective_options
                ):
                    # Keep the provider's disclosed default visible instead of
                    # guessing which differently-worded option it meant.
                    effective_options.append(selected_default)
                    repairs.append(
                        f"ambiguities.{index}.selected_default:added_to_options"
                    )
            elif collection_name == "assumptions":
                confirmation = item.get("requires_confirmation")
                if isinstance(confirmation, str):
                    # Providers sometimes put the clarification question in a
                    # boolean field.  Preserve the fact that confirmation was
                    # requested without copying prose into the typed field.
                    item["requires_confirmation"] = bool(confirmation.strip())
                    repairs.append(
                        f"assumptions.{index}.requires_confirmation:string_to_bool"
                    )
    conditioned_events = normalized.get("conditioned_events")
    if isinstance(conditioned_events, list):
        allowed = {
            "conditional",
            "future",
            "planned",
            "rumored",
            "proposed",
            "unknown_status",
        }
        for index, event in enumerate(conditioned_events):
            if not isinstance(event, dict):
                continue
            classification = event.get("classification")
            if not isinstance(classification, str):
                continue
            label = classification.strip().casefold().replace(" ", "_").replace("-", "_")
            aliases = {
                "conditioned": "conditional",
                "hypothetical": "conditional",
                "expected": "future",
                "forthcoming": "future",
                "plan": "planned",
                "planning": "planned",
                "rumor": "rumored",
                "speculative": "rumored",
                "proposal": "proposed",
                "uncertain": "unknown_status",
                "unknown": "unknown_status",
            }
            mapped = aliases.get(label, label)
            if mapped not in allowed:
                # Values such as "Corporate Finance" or "corporate_action"
                # describe an event category, not whether it happened.  Never
                # infer occurrence from the category; route it to research.
                mapped = "unknown_status"
            if mapped != classification:
                event["classification"] = mapped
                repairs.append(
                    f"conditioned_events.{index}.classification:label_to_status"
                )
    return normalized, repairs


def _mark_scope_placeholders(value: str) -> tuple[str, list[str]]:
    decisions: list[str] = []

    def replace(match: re.Match[str]) -> str:
        label = " ".join(match.group(1).split())
        decisions.append(f"normalized_question.placeholder:research_resolvable:{label}")
        return f"（待通过公开资料确定：{label}）"

    return _SCOPE_PLACEHOLDER.sub(replace, value), decisions


def build_user_prompt(
    question: str,
    *,
    as_of: date,
    language: str,
    feedback: str | None = None,
) -> str:
    retry = f"\nPrevious output failed validation: {feedback}\n" if feedback else ""
    return f"""Create a research scope card for this raw question as of {as_of.isoformat()} in {language}:

{question}

Return exactly these fields: title, normalized_question, entities, time_scope, focus_areas,
assumptions, ambiguities, conditioned_events.

Each entity requires: mention, selected_name, entity_type, identifiers, aliases,
candidate_official_domains, confidence, resolution_status, alternatives, rationale.
resolution_status is assumed_pending_verification, user_explicit, or unresolved. Candidate domains
are discovery hints only, never verified facts.

Keep the final JSON concise and below 3,500 output tokens: use 2-6 focus areas, at most 8
assumptions, at most 6 ambiguities, and at most 6 conditioned events. Keep each rationale and
objective to one short sentence. Think deeply, but do not place analysis or repeated explanations
in the final JSON.

time_scope requires: as_of, lookback_start or null, lookback_description,
forecast_horizon_months or null, rationale. Each focus area requires label, objective, importance,
source_needs. Each assumption requires statement, basis, materiality, must_verify,
requires_confirmation. Each ambiguity requires question, options, selected_default or null,
materiality, blocking, resolvable_by_research, rationale. Set blocking only when public research
cannot resolve the ambiguity and no reasonable disclosed default exists. Each conditioned event
requires mention, classification,
evidence_status set to unverified, and research_requirement.

The normalized question must preserve all named entities and explicitly distinguish observed facts
from hypotheses. Do not assert that a listing, financing, expansion, milestone, causal driver, or
future impact has occurred unless the user explicitly supplied that as an established fact. Do not
answer the research question.{retry}"""


def materialize_scope(
    draft: IntakeDraft,
    *,
    original_question: str,
    as_of: date,
    language: str,
    provider: str,
    model: str,
    response_repairs: tuple[str, ...] = (),
    created_by: str = "local-dev",
    sensitivity: str = "public",
    owner_authorized: bool = False,
    enabled_search_providers: list[str] | None = None,
) -> tuple[ResearchScopeCard, ResearchRunSpec]:
    assumptions = list(draft.assumptions)
    existing_statements = {item.statement.casefold() for item in assumptions}
    for entity in draft.entities:
        if entity.resolution_status != "assumed_pending_verification":
            continue
        statement = f"默认将“{entity.mention}”解释为“{entity.selected_name}”，该对应关系仍需一手资料核验。"
        if statement.casefold() not in existing_statements:
            assumptions.append(
                IntakeAssumption(
                    statement=statement,
                    basis=entity.rationale,
                    materiality="critical" if entity.confidence < 0.75 else "high",
                    must_verify=True,
                    requires_confirmation=entity.confidence < 0.6,
                )
            )
            existing_statements.add(statement.casefold())
    for event in draft.conditioned_events:
        statement = f"“{event.mention}”是待核验的{event.classification}事件，不能预设为已发生。"
        if statement.casefold() not in existing_statements:
            assumptions.append(
                IntakeAssumption(
                    statement=statement,
                    basis=event.research_requirement,
                    materiality="high",
                    must_verify=True,
                    requires_confirmation=False,
                )
            )
            existing_statements.add(statement.casefold())

    confirmation_reasons: list[str] = []
    scope_decisions: list[str] = []
    for entity in draft.entities:
        if entity.resolution_status == "unresolved" or entity.confidence < 0.6:
            confirmation_reasons.append(
                f"主体“{entity.mention}”无法高置信解析（confidence={entity.confidence:.2f}）"
            )
    ambiguities: list[IntakeAmbiguity] = []
    for index, ambiguity in enumerate(draft.ambiguities):
        effective_blocking = (
            ambiguity.blocking
            and not ambiguity.resolvable_by_research
            and ambiguity.selected_default is None
        )
        if effective_blocking != ambiguity.blocking:
            reason = (
                "public_research_can_resolve"
                if ambiguity.resolvable_by_research
                else "disclosed_default_selected"
            )
            scope_decisions.append(f"ambiguities.{index}.blocking:false:{reason}")
        effective = ambiguity.model_copy(update={"blocking": effective_blocking})
        ambiguities.append(effective)
        if effective.blocking:
            confirmation_reasons.append(ambiguity.question)
    for assumption in assumptions:
        if assumption.requires_confirmation and assumption.materiality == "critical":
            confirmation_reasons.append(assumption.statement)
    confirmation_reasons = list(dict.fromkeys(confirmation_reasons))
    safe_to_proceed = not confirmation_reasons
    if not safe_to_proceed:
        status = "needs_confirmation"
    elif assumptions or ambiguities or draft.conditioned_events:
        status = "ready_with_disclosed_assumptions"
    else:
        status = "ready"

    normalized_scope, placeholder_decisions = _mark_scope_placeholders(draft.normalized_question)
    scope_decisions.extend(placeholder_decisions)
    normalized_question = (
        f"原始问题：{original_question}\n\n"
        f"自动生成的研究范围（所有默认解释和事件状态均需证据核验）：{normalized_scope}"
    )
    card = ResearchScopeCard(
        original_question=original_question,
        normalized_question=normalized_question,
        title=draft.title,
        as_of=as_of,
        language=language,
        entities=draft.entities,
        time_scope=draft.time_scope.model_copy(update={"as_of": as_of}),
        focus_areas=draft.focus_areas,
        assumptions=assumptions,
        ambiguities=ambiguities,
        conditioned_events=draft.conditioned_events,
        status=status,
        safe_to_proceed=safe_to_proceed,
        confirmation_reasons=confirmation_reasons,
        scope_decisions=scope_decisions,
        provider=provider,
        model=model,
        response_repairs=list(response_repairs),
    )
    minimum_dimensions = min(6, max(3, len(draft.focus_areas)))
    maximum_dimensions = min(8, max(minimum_dimensions, len(draft.focus_areas) + 1))
    spec = ResearchRunSpec(
        id=f"intake-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}",
        title=draft.title,
        question=normalized_question,
        as_of=as_of,
        language=language,
        sensitivity=sensitivity,
        created_by=created_by,
        owner_authorized=owner_authorized,
        provider="deepseek",
        model=model,
        enabled_search_providers=enabled_search_providers
        or ["bocha", "brave", "exa", "searxng"],
        minimum_dimensions=minimum_dimensions,
        maximum_dimensions=maximum_dimensions,
        maximum_rounds=3,
        maximum_queries=min(48, max(24, maximum_dimensions * 6)),
        maximum_fetches=min(40, max(24, maximum_dimensions * 8)),
        maximum_acquisition_seconds=900,
        minimum_saturation_rounds=1,
        subject_entities=list(
            dict.fromkeys(
                value
                for entity in draft.entities
                for value in (
                    entity.mention,
                    entity.selected_name,
                    *entity.aliases,
                    *entity.identifiers.values(),
                )
                if value.strip()
            )
        ),
        subject_domains=[],
        required_document_identity_terms=[],
    )
    return card, spec


def deterministic_intake_draft(question: str, *, as_of: date) -> IntakeDraft:
    """Conservative intake fallback containing no inferred real-world facts."""

    future_or_conditional = bool(
        re.search(
            r"\u4e0a\u5e02\u540e|\u53d1\u884c\u540e|\u672a\u6765|\u8ba1\u5212|\u62df|\u4f20\u95fb|\u5982\u679c|\bafter\b|\bfuture\b|\bplanned\b|\bproposed\b|\bif\b",
            question,
            re.IGNORECASE,
        )
    )


    focus_values = (
        ("主体与口径", "核验用户问题中的主体、标识、术语定义与比较口径。", "critical", ["官方主体资料", "独立交叉来源"]),
        ("事件与最新状态", "核验指定事件是否发生、当前阶段、关键日期以及截至日期的最新进展。", "critical", ["官方公告", "监管或一手资料"]),
        ("核心事实与数据", "取得可回放的完整原文或原始数据，验证关键数量、日期和事实。", "critical", ["原始数据", "完整文件"]),
        ("原因与机制", "检验候选原因、传导机制和可以解释同一现象的替代因素。", "high", ["一手说明", "独立分析"]),
        ("反证与限制", "主动寻找相反证据、适用边界、口径限制与关键冲突。", "high", ["独立来源", "反证来源"]),
        ("变化历史与情景", "还原版本或时间线，并区分已发生事实、条件性影响和未来情景。", "high", ["历史版本", "最新一手资料"]),
    )
    conditioned = []
    if future_or_conditional:
        conditioned.append(
            ConditionedEvent(
                mention=question[:200],
                classification="conditional",
                research_requirement="先核验事件是否及何时发生，再研究后续影响；不得把用户措辞自动当成已成事实。",
            )
        )
    return IntakeDraft(
        title=question[:200],
        normalized_question=(
            f"围绕原始问题“{question}”，先核验主体、隐含口径、事件状态和时间范围，"
            "再取得完整一手资料与独立交叉来源，检查反证、限制、变化历史和最新进展，"
            "最后区分已证实事实、待证假设与条件性情景。"
        )[:2000],
        entities=[
            IntakeEntity(
                mention=question[:120],
                selected_name=question[:200],
                entity_type="用户明确给出的研究主题",
                confidence=1.0,
                resolution_status="user_explicit",
                rationale="模型入口不可用时仅保留用户原文，不推断别名、法律主体或证券标识。",
            )
        ],
        time_scope=IntakeTimeScope(
            as_of=as_of,
            lookback_start=as_of - timedelta(days=365),
            lookback_description="默认回看十二个月；如问题给出明确日期或事件窗口，以原始措辞优先并在研究中核验。",
            forecast_horizon_months=36 if future_or_conditional else None,
            rationale="确定性降级采用公开的通用默认值，不把默认时间窗伪装成用户已确认口径。",
        ),
        focus_areas=[
            IntakeFocus(label=label, objective=objective, importance=importance, source_needs=needs)
            for label, objective, importance, needs in focus_values
        ],
        assumptions=[
            IntakeAssumption(
                statement="自动需求理解模型连续失败，当前范围卡采用保守的确定性模板。",
                basis="模型输出不可解析或模型服务不可用；原始失败记录已保留。",
                materiality="high",
                must_verify=True,
                requires_confirmation=False,
            )
        ],
        ambiguities=[
            IntakeAmbiguity(
                question="用户未明确时间窗口时应采用何种回看范围？",
                options=["过去十二个月", "过去三十六个月", "从指定事件起点开始"],
                selected_default="过去十二个月",
                materiality="medium",
                blocking=False,
                resolvable_by_research=False,
                rationale="使用已披露默认值继续；最终报告必须显示时间口径。",
            )
        ],
        conditioned_events=conditioned,
    )


def confirm_scope_card(
    card: ResearchScopeCard,
    *,
    sensitivity: str = "public",
    created_by: str = "local-dev",
    owner_authorized: bool = False,
    model: str = "deepseek-v4-pro",
    enabled_search_providers: list[str] | None = None,
) -> tuple[ResearchScopeCard, ResearchRunSpec]:
    """Validate a user-edited card and convert it into an executable run spec."""

    unresolved = [
        entity.mention for entity in card.entities if entity.resolution_status == "unresolved"
    ]
    unanswered = [
        ambiguity.question
        for ambiguity in card.ambiguities
        if ambiguity.blocking and not ambiguity.selected_default
    ]
    if unresolved or unanswered:
        detail = [*(f"unresolved entity: {value}" for value in unresolved), *unanswered]
        raise ValueError("scope card still has blocking ambiguities: " + "; ".join(detail))
    ambiguities = [ambiguity.model_copy(update={"blocking": False}) for ambiguity in card.ambiguities]
    confirmed = card.model_copy(
        update={
            "ambiguities": ambiguities,
            "safe_to_proceed": True,
            "status": (
                "ready_with_disclosed_assumptions"
                if card.assumptions or ambiguities or card.conditioned_events
                else "ready"
            ),
            "confirmation_reasons": [],
            "scope_decisions": list(
                dict.fromkeys([*card.scope_decisions, "scope_card:user_confirmed"])
            ),
        }
    )
    minimum_dimensions = min(6, max(3, len(confirmed.focus_areas)))
    maximum_dimensions = min(8, max(minimum_dimensions, len(confirmed.focus_areas) + 1))
    subject_entities = list(
        dict.fromkeys(
            value
            for entity in confirmed.entities
            for value in (
                entity.mention,
                entity.selected_name,
                *entity.aliases,
                *entity.identifiers.values(),
            )
            if value.strip()
        )
    )
    return confirmed, ResearchRunSpec(
        id=f"confirmed-intake-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}",
        title=confirmed.title,
        question=confirmed.normalized_question,
        as_of=confirmed.as_of,
        language=confirmed.language,
        sensitivity=sensitivity,
        created_by=created_by,
        owner_authorized=owner_authorized,
        provider="deepseek",
        model=model,
        enabled_search_providers=enabled_search_providers
        or ["bocha", "brave", "exa", "searxng"],
        minimum_dimensions=minimum_dimensions,
        maximum_dimensions=maximum_dimensions,
        maximum_rounds=3,
        maximum_queries=min(48, max(24, maximum_dimensions * 6)),
        maximum_fetches=min(40, max(24, maximum_dimensions * 8)),
        maximum_acquisition_seconds=900,
        minimum_saturation_rounds=1,
        subject_entities=subject_entities,
    )


def intake_question(
    question: str,
    *,
    as_of: date,
    language: str,
    sensitivity: str,
    created_by: str,
    owner_authorized: bool,
    task_id: UUID,
    store: IntakeStore,
    provider: LLMProvider,
    enabled_search_providers: list[str] | None = None,
) -> tuple[ResearchScopeCard, ResearchRunSpec, UUID, UUID]:
    decision = decide_model_access(
        ModelAccessRequest(
            sensitivity=Sensitivity(sensitivity),
            deployment=ModelDeployment.REMOTE_SHARED,
            sends_raw_content=True,
            task_owner_authorized=owner_authorized,
            data_minimized=True,
        )
    )
    if not decision.allowed:
        raise PermissionError(f"model access denied: {decision.reason_code}")
    prompt_hash = hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest()
    input_id, _, _ = store.save_json(
        task_id=task_id,
        artifact_kind="research_intake_input",
        filename="research-intake-input.json",
        value={
            "schema_version": "0.1.0",
            "original_question": question,
            "as_of": as_of.isoformat(),
            "language": language,
            "prompt_template_sha256": prompt_hash,
        },
        sensitivity=sensitivity,
    )
    feedback: str | None = None
    last_error: Exception | None = None
    recoverable_codes = {"invalid_structured_response", "invalid_response_shape", "transport_error"}
    for attempt in range(1, 4):
        model_run_id = store.start_model_run(
            task_id=task_id,
            provider=provider.name,
            model=provider.model,
            purpose="research_intake_scope_resolution",
            prompt_template_sha256=prompt_hash,
            input_artifact_ids=[input_id],
            raw_sensitive_data_sent=sensitivity != "public",
            policy_decision=decision.model_dump(mode="json"),
            request_metadata={
                "attempt": attempt,
                "response_format": "json_object",
                "thinking_enabled": getattr(provider, "thinking_enabled", False),
                "reasoning_effort": getattr(provider, "reasoning_effort", None),
            },
        )
        response = None
        output_id: UUID | None = None
        normalization_id: UUID | None = None
        try:
            response = provider.generate_json(
                system_prompt=SYSTEM_PROMPT,
                user_prompt=build_user_prompt(question, as_of=as_of, language=language, feedback=feedback),
                max_tokens=6000,
            )
            output_id, _, _ = store.save_json(
                task_id=task_id,
                artifact_kind="research_intake_model_output",
                filename=f"research-intake-output-attempt-{attempt}.json",
                value=response.content,
                sensitivity=sensitivity,
                parent_artifact_id=input_id,
            )
            normalized_content, normalizations = normalize_intake_payload(response.content)
            if normalizations:
                normalization_id, _, _ = store.save_json(
                    task_id=task_id,
                    artifact_kind="research_intake_normalization",
                    filename=f"research-intake-normalization-attempt-{attempt}.json",
                    value={
                        "schema_version": "0.1.0",
                        "repairs": normalizations,
                        "normalized_payload": normalized_content,
                    },
                    sensitivity=sensitivity,
                    parent_artifact_id=output_id,
                )
            draft = IntakeDraft.model_validate(normalized_content)
            card, spec = materialize_scope(
                draft,
                original_question=question,
                as_of=as_of,
                language=language,
                provider=provider.name,
                model=response.model,
                response_repairs=(*response.structured_response_repairs, *normalizations),
                created_by=created_by,
                sensitivity=sensitivity,
                owner_authorized=owner_authorized,
                enabled_search_providers=enabled_search_providers,
            )
        except (ValidationError, ValueError, ModelProviderError) as error:
            last_error = error
            diagnostics = error.diagnostics if isinstance(error, ModelProviderError) else {}
            error_code = error.code if isinstance(error, ModelProviderError) else "invalid_intake_scope"
            will_retry = attempt < 3 and (
                not isinstance(error, ModelProviderError) or error.code in recoverable_codes
            )
            failure_id = output_id
            if isinstance(error, ModelProviderError) and error.raw_content is not None:
                failure_id, _, _ = store.save_json(
                    task_id=task_id,
                    artifact_kind="research_intake_invalid_model_output",
                    filename=f"research-intake-invalid-attempt-{attempt}.json",
                    value={
                        "error_code": error.code,
                        "diagnostics": diagnostics,
                        "raw_content": error.raw_content,
                        "will_retry": will_retry,
                    },
                    sensitivity=sensitivity,
                    parent_artifact_id=input_id,
                )
            store.finish_model_run(
                task_id=task_id,
                model_run_id=model_run_id,
                output_artifact_id=failure_id,
                latency_ms=diagnostics.get("latency_ms") if diagnostics else (response.latency_ms if response else None),
                input_tokens=diagnostics.get("input_tokens") if diagnostics else (response.input_tokens if response else None),
                prompt_cache_hit_tokens=diagnostics.get("prompt_cache_hit_tokens") if diagnostics else (response.prompt_cache_hit_tokens if response else None),
                prompt_cache_miss_tokens=diagnostics.get("prompt_cache_miss_tokens") if diagnostics else (response.prompt_cache_miss_tokens if response else None),
                output_tokens=diagnostics.get("output_tokens") if diagnostics else (response.output_tokens if response else None),
                total_tokens=diagnostics.get("total_tokens") if diagnostics else (response.total_tokens if response else None),
                estimated_cost=None,
                cost_currency=None,
                cost_basis=None,
                error_code=error_code,
            )
            store.append_event(
                task_id,
                "research.intake.failed",
                "research-intake-controller",
                {"attempt": attempt, "error_code": error_code, "will_retry": will_retry},
            )
            if will_retry:
                feedback = str(error)[:1800]
                continue
            break
        else:
            store.finish_model_run(
                task_id=task_id,
                model_run_id=model_run_id,
                output_artifact_id=output_id,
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
            card_id, _, _ = store.save_json(
                task_id=task_id,
                artifact_kind="research_scope_card",
                filename="research-scope-card.json",
                value=card.model_dump(mode="json"),
                sensitivity=sensitivity,
                parent_artifact_id=normalization_id or output_id,
            )
            spec_id, _, _ = store.save_json(
                task_id=task_id,
                artifact_kind="research_run_spec",
                filename="research-run-spec.json",
                value=spec.model_dump(mode="json"),
                sensitivity=sensitivity,
                parent_artifact_id=card_id,
            )
            store.append_event(
                task_id,
                "research.intake.completed",
                "research-intake-controller",
                {
                    "scope_card_artifact_id": str(card_id),
                    "spec_artifact_id": str(spec_id),
                    "status": card.status,
                    "safe_to_proceed": card.safe_to_proceed,
                    "entity_count": len(card.entities),
                    "assumption_count": len(card.assumptions),
                    "conditioned_event_count": len(card.conditioned_events),
                },
            )
            return card, spec, card_id, spec_id
    assert last_error is not None
    draft = deterministic_intake_draft(question, as_of=as_of)
    card, spec = materialize_scope(
        draft,
        original_question=question,
        as_of=as_of,
        language=language,
        provider="deterministic_fallback",
        model="intake-template-v1",
        response_repairs=("model_intake_failed:deterministic_fallback",),
        created_by=created_by,
        sensitivity=sensitivity,
        owner_authorized=owner_authorized,
        enabled_search_providers=enabled_search_providers,
    )
    fallback_id, _, _ = store.save_json(
        task_id=task_id,
        artifact_kind="research_intake_fallback",
        filename="research-intake-fallback.json",
        value={
            "schema_version": "0.1.0",
            "failed_provider": provider.name,
            "failed_model": provider.model,
            "reason": str(last_error)[:1800],
            "strategy": "deterministic_intake_template_v1",
            "draft": draft.model_dump(mode="json"),
        },
        sensitivity=sensitivity,
        parent_artifact_id=input_id,
    )
    card_id, _, _ = store.save_json(
        task_id=task_id,
        artifact_kind="research_scope_card",
        filename="research-scope-card.json",
        value=card.model_dump(mode="json"),
        sensitivity=sensitivity,
        parent_artifact_id=fallback_id,
    )
    spec_id, _, _ = store.save_json(
        task_id=task_id,
        artifact_kind="research_run_spec",
        filename="research-run-spec.json",
        value=spec.model_dump(mode="json"),
        sensitivity=sensitivity,
        parent_artifact_id=card_id,
    )
    store.append_event(
        task_id,
        "research.intake.deterministic_fallback",
        "research-intake-controller",
        {
            "failed_provider": provider.name,
            "failed_model": provider.model,
            "scope_card_artifact_id": str(card_id),
            "spec_artifact_id": str(spec_id),
            "safe_to_proceed": card.safe_to_proceed,
        },
    )
    return card, spec, card_id, spec_id


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Resolve a raw question into an auditable scope card")
    parser.add_argument("--question", required=True)
    parser.add_argument("--as-of", type=date.fromisoformat, default=date.today())
    parser.add_argument("--language", default="zh-CN")
    parser.add_argument(
        "--sensitivity",
        choices=("public", "internal", "confidential", "restricted"),
        default="public",
    )
    parser.add_argument("--created-by", default="local-dev")
    parser.add_argument("--owner-authorized", action="store_true")
    parser.add_argument("--model", default="deepseek-v4-pro")
    parser.add_argument("--output", type=Path)
    return parser


def main() -> int:
    from ..environment import load_env_file
    from ..llm import DeepSeekProvider
    from ..task_store import TaskStore

    args = _parser().parse_args()
    load_env_file(Path(".env"))
    with TaskStore() as store:
        task_id = store.create_task(
            title=args.question[:200],
            task_type="research_intake",
            sensitivity=args.sensitivity,
            created_by=args.created_by,
            policy={
                "as_of": args.as_of.isoformat(),
                "research_intake": "automatic_audited_scope_card",
                "research_started": False,
            },
        )
        store.set_task_status(task_id, "running")
        provider = DeepSeekProvider(
            api_key=os.environ["DEEPSEEK_API_KEY"],
            base_url=os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
            model=args.model,
        )
        try:
            card, spec, card_id, spec_id = intake_question(
                args.question,
                as_of=args.as_of,
                language=args.language,
                sensitivity=args.sensitivity,
                created_by=args.created_by,
                owner_authorized=args.owner_authorized,
                task_id=task_id,
                store=store,
                provider=provider,
            )
        except Exception as error:
            store.set_task_status(task_id, "failed")
            store.append_event(
                task_id,
                "research.intake.controller_failed",
                "research-intake-controller",
                {
                    "error_code": getattr(error, "code", type(error).__name__),
                    "error_type": type(error).__name__,
                },
            )
            raise
        store.set_task_status(task_id, "review")
    value = {
        "task_id": str(task_id),
        "status": card.status,
        "safe_to_proceed": card.safe_to_proceed,
        "scope_card_artifact_id": str(card_id),
        "spec_artifact_id": str(spec_id),
        "scope_card": card.model_dump(mode="json"),
        "research_spec": spec.model_dump(mode="json"),
    }
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    print(json.dumps(value, ensure_ascii=False))
    return 0 if card.safe_to_proceed else 2


if __name__ == "__main__":
    raise SystemExit(main())
