"""Evidence-grounded Claim--counterevidence--report closure for research runs."""

from __future__ import annotations

import hashlib
import json
import argparse
import os
import re
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..acquisition.contracts import SourceIntent
from ..acquisition.urls import normalize_url
from ..claim_automation.contracts import ClaimType, GeneratedClaim, GeneratedClaimBatch
from ..claim_automation.gates import GATE_ALGORITHM_VERSION, validate_candidate
from ..claim_automation.runner import normalize_model_payload
from ..governance import ModelAccessRequest, ModelDeployment, Sensitivity, decide_model_access
from ..llm import LLMProvider, ModelProviderError, StructuredModelResponse
from ..source_quality.classification import classify_source, registrable_domain
from ..source_quality.contracts import (
    ClassificationMethod,
    DomainPolicy,
    EvidenceDirectness,
    Independence,
    SourceAccessStatus,
    SourceDocument,
    SourceObservation,
    SourceType,
    ReviewStatus,
)
from ..source_quality.fingerprints import build_content_fingerprint
from ..source_quality.graph import build_source_graph
from .contracts import (
    DimensionCoverage,
    EvidenceSource,
    QueryIntent,
    ResearchPlan,
    ResearchRunSpec,
    ResearchRunReport,
    StopDecision,
    StopOutcome,
)


CLAIM_SYSTEM_PROMPT = """You create auditable candidate Claims from immutable evidence blocks.
Return one JSON object only. Use no outside knowledge. Every Claim remains status="proposed".
The source_language_statement must use the language of its cited evidence and contain only facts that
the evidence text supports. The target-language statement must preserve the same scope, negation,
numbers, exceptions, and attribution. Never describe a vendor statement as independently verified.
Every exact_quote must equal the complete supplied block text byte-for-byte: never shorten it.
Prefer atomic Claims. When evidence contains an exception, conflict, or limitation, preserve it.
"""


REPAIR_SYSTEM_PROMPT = """You repair one proposed Claim after deterministic grounding gates failed.
Return one JSON object only. Use no outside knowledge. Evidence is immutable: keep the same block_id,
exact_quote, relation, external_id, and status. Revise only wording or structured Claim fields needed
to remove unsupported language. Do not delete a supported limitation just to pass a gate.
"""


COUNTER_REVIEW_SYSTEM_PROMPT = """You perform an adversarial evidence review of one proposed Claim.
Return one JSON object only. Use only the supplied counterevidence, limitation, and change-history
blocks. Decide uphold, qualify, refute, or insufficient. If qualify/refute, return a complete revised
proposed Claim with exact full-block quotations. Do not expose private chain-of-thought; provide only a
short evidence-based rationale summary and unresolved questions.
"""


TRANSLATION_REVIEW_SYSTEM_PROMPT = """You verify target-language Claim fidelity against a
source-language Claim and its immutable evidence. Return one JSON object only. Check terminology,
acronyms, entities, negation, quantities, scope, attribution, exceptions, and temporal meaning. Do
not use outside knowledge. If any meaning differs, set equivalent=false and provide a corrected
target-language statement that adds nothing beyond the source-language Claim and evidence. Do not
expose private chain-of-thought; return only issue codes and a short review summary.
"""


class _SynchronizedStore:
    """Serialize one connection-backed store while model HTTP calls run concurrently."""

    def __init__(self, store: Any) -> None:
        self._store = store
        self._lock = threading.RLock()

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._store, name)
        if not callable(value):
            return value

        def synchronized(*args: Any, **kwargs: Any) -> Any:
            with self._lock:
                return value(*args, **kwargs)

        return synchronized


class ReportSourceRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: UUID
    url: str
    registrable_domain: str
    dimension_ids: list[str]
    intents: list[QueryIntent]
    raw_artifact_id: UUID
    parsed_blocks_artifact_id: UUID
    assessment: dict[str, Any]
    independence_cluster: str


class ClaimAuditRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dimension_id: str
    original_candidate: dict[str, Any]
    revisions: list[dict[str, Any]] = Field(default_factory=list)
    final_candidate: dict[str, Any] | None = None
    grounding_validation: dict[str, Any]
    counter_review: dict[str, Any] | None = None
    translation_review: dict[str, Any] | None = None
    outcome: Literal[
        "accepted",
        "rejected",
        "repair_exhausted",
        "counter_review_failed",
        "translation_review_failed",
    ]
    confidence: Literal["high", "moderate", "low"] | None = None


class FinalResearchReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.1.0"] = "0.1.0"
    task_id: UUID
    question: str
    as_of: str
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    status: Literal["verified", "draft_with_gaps", "blocked_no_verified_claims"]
    answer: list[dict[str, Any]]
    contradictions_and_boundaries: list[dict[str, Any]]
    unresolved_gaps: list[dict[str, Any]]
    sources: list[ReportSourceRecord]
    methodology: list[str]
    publication_gate: dict[str, Any]


class ReportClosureResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["verified", "draft_with_gaps", "blocked_no_verified_claims"]
    accepted_claim_count: int = Field(ge=0)
    rejected_claim_count: int = Field(ge=0)
    source_quality_artifact_id: UUID
    evidence_packet_artifact_id: UUID
    claim_audit_artifact_id: UUID
    final_report_json_artifact_id: UUID
    final_report_markdown_artifact_id: UUID
    closure_artifact_id: UUID
    final_report: FinalResearchReport


def _domain_from_url(url: str) -> str:
    try:
        return registrable_domain(url)
    except ValueError:
        return (urlsplit(url).hostname or "").lower()


def _load_blocks(
    *,
    task_id: UUID,
    store: Any,
    evidence_sources: list[EvidenceSource],
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    all_blocks: list[dict[str, Any]] = []
    blocks_by_url: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for source in evidence_sources:
        if (
            source.status != "fetched"
            or source.raw_artifact_id is None
            or source.parsed_blocks_artifact_id is None
        ):
            continue
        value = json.loads(store.load_artifact_bytes(task_id, source.parsed_blocks_artifact_id))
        if not isinstance(value, list):
            continue
        source_url = source.final_url or source.requested_url
        for raw_block in value:
            if not isinstance(raw_block, dict) or not raw_block.get("id") or not raw_block.get("text"):
                continue
            block = {
                **raw_block,
                "source_url": source_url,
                "registrable_domain": source.registrable_domain,
                "dimension_ids": list(source.dimension_ids),
                "intents": [item.value for item in source.intents],
                "raw_artifact_id": str(source.raw_artifact_id),
                "parsed_blocks_artifact_id": str(source.parsed_blocks_artifact_id),
            }
            all_blocks.append(block)
            blocks_by_url[source_url].append(block)
    return all_blocks, dict(blocks_by_url)


def _domain_policy(spec: ResearchRunSpec, plan: ResearchPlan) -> DomainPolicy:
    planned_official_domains = {
        domain
        for query in plan.queries
        if query.source_intent == SourceIntent.OFFICIAL
        for domain in query.include_domains
    }
    return DomainPolicy(
        subject_domains=set(spec.subject_domains) | planned_official_domains,
        competitor_domains=set(spec.competitor_domains),
        independent_media_domains=set(spec.independent_media_domains),
        seo_aggregator_domains=set(spec.seo_aggregator_domains),
    )


def _apply_planned_domain_review(
    assessment: Any,
    *,
    source: EvidenceSource,
    plan: ResearchPlan,
) -> Any:
    """Resolve only the review state for an explicitly planned and fetched domain.

    The model's domain role does not change directness, independence, or conflict
    risk.  It only supplies an auditable automatic review decision so an
    autonomous report is not impossible for every publisher absent from a
    hand-maintained allowlist.
    """

    if not assessment.needs_review:
        return assessment
    associated_query_ids = set(source.query_ids)
    domain = source.registrable_domain.casefold()
    matched_roles: set[str] = set()
    for query in plan.queries:
        if query.id not in associated_query_ids:
            continue
        planned_domains = {
            registrable_domain(f"https://{planned.casefold().strip('.')}")
            for planned in query.include_domains
        }
        if domain in planned_domains:
            matched_roles.add(query.source_intent.value)
    if not matched_roles:
        return assessment
    return assessment.model_copy(
        update={
            "classification_method": ClassificationMethod.MODEL_SUGGESTION,
            "classification_confidence": min(
                assessment.classification_confidence, 0.7
            ),
            "review_status": ReviewStatus.AUTO_CONFIRMED,
            "needs_review": False,
            "reasons": [
                *assessment.reasons,
                "publisher_domain_was_explicitly_scoped_by_the_research_plan",
                f"planned_source_roles:{','.join(sorted(matched_roles))}",
                "automatic_role_confirmation_does_not_establish_independence_or_truth",
            ],
        }
    )


def _assess_sources(
    *,
    spec: ResearchRunSpec,
    plan: ResearchPlan,
    evidence_sources: list[EvidenceSource],
    blocks_by_url: dict[str, list[dict[str, Any]]],
    store: Any,
    task_id: UUID,
) -> tuple[list[ReportSourceRecord], dict[str, dict[str, Any]], dict[str, Any]]:
    policy = _domain_policy(spec, plan)
    documents: list[SourceDocument] = []
    source_by_document_id: dict[UUID, EvidenceSource] = {}
    for source in evidence_sources:
        if (
            source.status != "fetched"
            or source.raw_artifact_id is None
            or source.parsed_blocks_artifact_id is None
        ):
            continue
        url = source.final_url or source.requested_url
        blocks = blocks_by_url.get(url, [])
        body_text = "\n".join(str(block.get("text", "")) for block in blocks)
        title = next(
            (str(block["text"]) for block in blocks if block.get("block_type") == "heading"),
            "",
        )
        assessment = classify_source(
            SourceObservation(
                url=url,
                title=title,
                body_text=body_text,
                access_status=SourceAccessStatus.FETCHED,
                discovery_only=False,
            ),
            policy,
            as_of=spec.as_of,
        )
        assessment = _apply_planned_domain_review(
            assessment,
            source=source,
            plan=plan,
        )
        fingerprint = build_content_fingerprint(body_text or url)
        document = SourceDocument(
            task_id=task_id,
            artifact_id=source.raw_artifact_id,
            original_url=source.requested_url,
            normalized_url=normalize_url(url),
            registrable_domain=source.registrable_domain,
            title=title,
            access_status=SourceAccessStatus.FETCHED,
            normalized_text_sha256=fingerprint.normalized_text_sha256,
            simhash64=fingerprint.simhash64,
            minhash_signature=fingerprint.minhash_signature,
            assessment=assessment,
            discovery_metadata={
                "dimension_ids": source.dimension_ids,
                "intents": [item.value for item in source.intents],
                "parsed_blocks_artifact_id": str(source.parsed_blocks_artifact_id),
            },
        )
        documents.append(document)
        source_by_document_id[document.id] = source
    graph = build_source_graph(documents)
    independence_by_source: dict[UUID, str] = {}
    for cluster in graph.clusters:
        if cluster.kind != "independence":
            continue
        for source_id in cluster.member_source_ids:
            independence_by_source[source_id] = cluster.key
    records: list[ReportSourceRecord] = []
    assessments_by_url: dict[str, dict[str, Any]] = {}
    for document in documents:
        source = source_by_document_id[document.id]
        assessment_value = document.assessment.model_dump(mode="json")
        record = ReportSourceRecord(
            source_id=document.id,
            url=document.normalized_url,
            registrable_domain=document.registrable_domain,
            dimension_ids=source.dimension_ids,
            intents=source.intents,
            raw_artifact_id=source.raw_artifact_id,
            parsed_blocks_artifact_id=source.parsed_blocks_artifact_id,
            assessment=assessment_value,
            independence_cluster=independence_by_source.get(
                document.id, f"source:{document.id}"
            ),
        )
        records.append(record)
        assessments_by_url[document.normalized_url] = {
            **assessment_value,
            "source_id": str(document.id),
            "independence_cluster": record.independence_cluster,
        }
    artifact_value = {
        "schema_version": "0.1.0",
        "task_id": str(task_id),
        "domain_policy": policy.model_dump(mode="json"),
        "sources": [record.model_dump(mode="json") for record in records],
        "graph": graph.model_dump(mode="json"),
    }
    return records, assessments_by_url, artifact_value


def _block_score(
    block: dict[str, Any], keywords: list[str], identity_terms: list[str] | None = None
) -> tuple[int, int, int, int, int, int, str, int]:
    text = str(block.get("text", ""))
    lowered = text.casefold()
    keyword_hits = sum(keyword.casefold() in lowered for keyword in keywords if keyword.strip())
    identity_hits = sum(
        term.casefold() in lowered for term in (identity_terms or []) if term.strip()
    )
    block_type = str(block.get("block_type", ""))
    substance_score = {
        "paragraph": 3,
        "table_cell": 2,
        "code": 2,
        "list_item": 0,
        "heading": 0,
    }.get(block_type, 1)
    intents = set(block.get("intents", []))
    adversarial = int(bool(intents & {"counterevidence", "limitation", "change_history"}))
    assessment = block.get("source_assessment") or {}
    directness = assessment.get("evidence_directness")
    directness_score = {"primary": 3, "secondary": 2, "tertiary": 0}.get(directness, 1)
    reviewed_score = int(
        assessment.get("needs_review") is not True
        and assessment.get("review_status") != ReviewStatus.PENDING.value
    )
    return (
        -reviewed_score,
        -identity_hits,
        -substance_score,
        -keyword_hits,
        -directness_score,
        -adversarial,
        str(block.get("source_url", "")),
        int(block.get("sequence", 0)),
    )


def _dimension_relevance_terms(dimension: Any) -> list[str]:
    """Expand a small, auditable cross-language research vocabulary for lexical reranking."""

    terms = list(dimension.keywords)
    context = " ".join(
        [
            str(dimension.label),
            str(dimension.research_goal),
            *[str(item) for item in dimension.keywords],
            *[str(query.text) for query in dimension.queries],
        ]
    ).casefold()
    aliases = (
        (("业绩", "财务结果"), ("financial results", "business results", "earnings", "quarterly results")),
        (("投资者", "投资人"), ("investor relations", "investor communication")),
        (("电话会议",), ("earnings call", "conference call", "transcript")),
        (("风险",), ("risk factor", "risk factors")),
        (("竞争",), ("competition", "competitor", "competitive")),
        (("监管", "申报", "年报"), ("filing", "annual report", "20-f", "10-k")),
        (("长鑫",), ("cxmt", "changxin memory", "changxin")),
        (("股价", "股票价格"), ("share price", "stock price")),
        (("上市",), ("ipo", "listing", "listed")),
        (("市场份额",), ("market share",)),
        (("产能",), ("capacity", "production capacity")),
    )
    for triggers, expansions in aliases:
        if any(trigger in context for trigger in triggers):
            terms.extend(expansions)
    return list(dict.fromkeys(term for term in terms if term.strip()))


def _select_evidence_blocks(
    *,
    plan: ResearchPlan,
    all_blocks: list[dict[str, Any]],
    assessments_by_url: dict[str, dict[str, Any]],
    limit_per_dimension: int,
    identity_terms: list[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    selected: dict[str, list[dict[str, Any]]] = {}
    for dimension in plan.dimensions:
        candidates: list[dict[str, Any]] = []
        for block in all_blocks:
            if dimension.id not in block.get("dimension_ids", []):
                continue
            text = str(block.get("text", ""))
            if block.get("block_type") == "heading" or len(text.strip()) < 40 or len(text) > 6000:
                continue
            try:
                normalized_source_url = normalize_url(str(block["source_url"]))
            except ValueError:
                normalized_source_url = str(block["source_url"])
            candidates.append(
                {
                    **block,
                    "source_assessment": assessments_by_url.get(normalized_source_url, {}),
                }
            )
        relevance_terms = _dimension_relevance_terms(dimension)
        candidates.sort(key=lambda item: _block_score(item, relevance_terms, identity_terms))
        chosen: list[dict[str, Any]] = []
        chosen_ids: set[str] = set()
        chosen_texts: set[str] = set()
        chosen_per_url: dict[str, int] = defaultdict(int)
        max_blocks_per_url = max(2, min(4, limit_per_dimension // 4))

        def add(item: dict[str, Any]) -> None:
            block_id = str(item["id"])
            source_url = str(item.get("source_url", ""))
            normalized_text = " ".join(str(item.get("text", "")).casefold().split())
            if (
                block_id not in chosen_ids
                and normalized_text not in chosen_texts
                and len(chosen) < limit_per_dimension
                and chosen_per_url[source_url] < max_blocks_per_url
            ):
                chosen.append(item)
                chosen_ids.add(block_id)
                chosen_texts.add(normalized_text)
                chosen_per_url[source_url] += 1

        for required_intent in (
            "support",
            "counterevidence",
            "limitation",
            "change_history",
        ):
            candidate = next(
                (item for item in candidates if required_intent in item.get("intents", [])),
                None,
            )
            if candidate:
                add(candidate)
        seen_domains = {str(item.get("registrable_domain", "")) for item in chosen}
        for item in candidates:
            domain = str(item.get("registrable_domain", ""))
            if domain not in seen_domains:
                add(item)
                seen_domains.add(domain)
        for item in candidates:
            add(item)
        selected[dimension.id] = chosen
    return selected


def _model_call(
    *,
    task_id: UUID,
    spec: ResearchRunSpec,
    store: Any,
    provider: LLMProvider,
    purpose: str,
    system_prompt: str,
    user_prompt: str,
    input_value: dict[str, Any],
    input_kind: str,
    output_kind: str,
    filename_stem: str,
    policy_decision: dict[str, Any],
    max_tokens: int,
    parent_artifact_id: UUID | None = None,
    progress_callback: Callable[[str, dict[str, Any]], None] | None = None,
    progress_context: dict[str, Any] | None = None,
) -> tuple[StructuredModelResponse, UUID, UUID]:
    input_id, _, input_digest = store.save_json(
        task_id=task_id,
        artifact_kind=input_kind,
        filename=f"{filename_stem}-input.json",
        value=input_value,
        sensitivity=spec.sensitivity,
        parent_artifact_id=parent_artifact_id,
    )
    prompt_hash = hashlib.sha256(system_prompt.encode("utf-8")).hexdigest()
    recoverable_codes = {"invalid_structured_response", "invalid_response_shape", "transport_error"}
    context = dict(progress_context or {})
    for attempt in range(1, 3):
        call_started = time.monotonic()
        if progress_callback is not None:
            progress_callback(
                "model_call_started",
                {**context, "purpose": purpose, "attempt": attempt},
            )
        model_run_id = store.start_model_run(
            task_id=task_id,
            provider=provider.name,
            model=provider.model,
            purpose=purpose,
            prompt_template_sha256=prompt_hash,
            input_artifact_ids=[input_id],
            raw_sensitive_data_sent=spec.sensitivity != "public",
            policy_decision=policy_decision,
            request_metadata={
                "attempt": attempt,
                "input_sha256": input_digest,
                "response_format": "json_object",
                "max_tokens": max_tokens,
                "thinking_enabled": getattr(provider, "thinking_enabled", False),
                "reasoning_effort": getattr(provider, "reasoning_effort", None),
            },
        )
        heartbeat_stop = threading.Event()
        heartbeat_thread: threading.Thread | None = None
        if progress_callback is not None:
            def heartbeat() -> None:
                while not heartbeat_stop.wait(spec.report_progress_heartbeat_seconds):
                    progress_callback(
                        "model_call_heartbeat",
                        {
                            **context,
                            "purpose": purpose,
                            "attempt": attempt,
                            "elapsed_seconds": round(time.monotonic() - call_started, 3),
                        },
                    )

            heartbeat_thread = threading.Thread(
                target=heartbeat,
                name=f"report-heartbeat-{purpose}",
                daemon=True,
            )
            heartbeat_thread.start()
        try:
            response = provider.generate_json(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                max_tokens=max_tokens,
            )
            output_id, _, _ = store.save_json(
                task_id=task_id,
                artifact_kind=output_kind,
                filename=f"{filename_stem}-attempt-{attempt:02d}-output.json",
                value={
                    "payload": response.content,
                    "diagnostics": {
                        "response_model": response.model,
                        "request_id": response.request_id,
                        "thinking_enabled": response.thinking_enabled,
                        "reasoning_effort": response.reasoning_effort,
                        "reasoning_character_count": response.reasoning_character_count,
                        "finish_reason": response.finish_reason,
                    },
                },
                sensitivity=spec.sensitivity,
                parent_artifact_id=input_id,
            )
        except ModelProviderError as error:
            heartbeat_stop.set()
            if heartbeat_thread is not None:
                heartbeat_thread.join(timeout=1)
            if progress_callback is not None:
                progress_callback(
                    "model_call_failed",
                    {
                        **context,
                        "purpose": purpose,
                        "attempt": attempt,
                        "error_code": error.code,
                        "elapsed_seconds": round(time.monotonic() - call_started, 3),
                    },
                )
            diagnostics = error.diagnostics or {}
            failure_id, _, _ = store.save_json(
                task_id=task_id,
                artifact_kind=f"{output_kind}_failure",
                filename=f"{filename_stem}-attempt-{attempt:02d}-failure.json",
                value={
                    "error_code": error.code,
                    "status_code": error.status_code,
                    "raw_final_content": error.raw_content,
                    "diagnostics": diagnostics,
                    "will_retry": attempt < 2 and error.code in recoverable_codes,
                },
                sensitivity=spec.sensitivity,
                parent_artifact_id=input_id,
            )
            store.finish_model_run(
                task_id=task_id,
                model_run_id=model_run_id,
                output_artifact_id=failure_id,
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
            if attempt < 2 and error.code in recoverable_codes:
                continue
            raise
        finally:
            heartbeat_stop.set()
            if heartbeat_thread is not None and heartbeat_thread.is_alive():
                heartbeat_thread.join(timeout=1)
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
        if progress_callback is not None:
            progress_callback(
                "model_call_completed",
                {
                    **context,
                    "purpose": purpose,
                    "attempt": attempt,
                    "elapsed_seconds": round(time.monotonic() - call_started, 3),
                    "input_tokens": response.input_tokens,
                    "output_tokens": response.output_tokens,
                },
            )
        return response, input_id, output_id
    raise AssertionError("model retry loop exited without a response")


def _claim_prompt(
    *,
    spec: ResearchRunSpec,
    dimension: Any,
    blocks: list[dict[str, Any]],
    external_id_start: int,
    validation_feedback: str | None = None,
) -> tuple[str, dict[str, Any]]:
    block_values = [
        {
            "block_id": str(block["id"]),
            "source_url": block["source_url"],
            "source_intents": block.get("intents", []),
            "source_assessment": block.get("source_assessment", {}),
            "text": block["text"],
        }
        for block in blocks
    ]
    input_value = {
        "schema_version": "0.1.0",
        "question": spec.question,
        "as_of": str(spec.as_of),
        "target_language": spec.language,
        "dimension": dimension.model_dump(mode="json"),
        "external_id_start": external_id_start,
        "maximum_claims": spec.report_max_claims_per_dimension,
        "blocks": block_values,
        "validation_feedback": validation_feedback,
    }
    feedback = f"\nPrevious output validation error: {validation_feedback}\n" if validation_feedback else ""
    user_prompt = f"""Question: {spec.question}
As of: {spec.as_of}. Target language: {spec.language}.
Research dimension {dimension.id}: {dimension.label}
Goal: {dimension.research_goal}
Generate 1 to {spec.report_max_claims_per_dimension} candidate Claims only when directly supported.
For a material Claim, cite two distinct publisher domains when the supplied blocks support the
same atomic fact; if only one admissible source supports it, keep the Claim narrowly attributed.
Use sequential external IDs starting at F4-A{external_id_start:03d}.
Return exactly this top-level shape: schema_version, claims, generation_notes,
omitted_uncertain_topics. Each Claim must contain external_id, statement,
source_language_statement, claim_type, subject, temporal_scope, numeric_value, unit,
billing_basis, qualifiers, materiality, model_confidence, status, evidence.
For every quantitative Claim, billing_basis is the measurement basis (for example closing price,
daily percentage change, year-over-year growth, market share, or annual billing); it is required
even when the Claim is not about a subscription price.
materiality must be exactly material|non_material. model_confidence must be a
number from 0 to 1, never a label such as high, moderate, or low.
claim_type is quantitative|capability|policy|retention|audit|limitation|conflict.
Evidence relation is supports|refutes|qualifies|context. Copy complete block text.
{feedback}Evidence blocks:
{json.dumps(block_values, ensure_ascii=False, separators=(',', ':'))}
"""
    return user_prompt, input_value


def _anchor_missing_evidence_block_ids(
    payload: dict[str, Any],
    blocks: list[dict[str, Any]],
) -> list[str]:
    """Re-anchor only when a complete quote uniquely identifies one supplied immutable block."""

    repairs: list[str] = []
    blocks_by_quote: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for block in blocks:
        blocks_by_quote[str(block.get("text", ""))].append(block)
    for claim_index, claim in enumerate(payload.get("claims", [])):
        if not isinstance(claim, dict):
            continue
        for evidence_index, evidence in enumerate(claim.get("evidence", [])):
            if not isinstance(evidence, dict):
                continue
            if evidence.get("block_id"):
                continue
            exact_quote = evidence.get("exact_quote")
            matches = blocks_by_quote.get(exact_quote, []) if isinstance(exact_quote, str) else []
            if len(matches) == 1:
                evidence["block_id"] = str(matches[0]["id"])
                repairs.append(
                    f"claims.{claim_index}.evidence.{evidence_index}.block_id:"
                    "unique_exact_quote_reanchor"
                )
    return repairs


def _restore_truncated_quotes_for_known_blocks(
    claim_value: dict[str, Any],
    blocks_by_id: dict[str, dict[str, Any]],
) -> list[str]:
    """Restore a full quote only when the returned quote is a substring of its known block."""

    repairs: list[str] = []
    for index, evidence in enumerate(claim_value.get("evidence", [])):
        if not isinstance(evidence, dict) or not evidence.get("block_id"):
            continue
        block = blocks_by_id.get(str(evidence["block_id"]))
        quote = evidence.get("exact_quote")
        if block is None or not isinstance(quote, str):
            continue
        full_text = str(block["text"])
        if quote == full_text:
            continue
        normalized_quote = " ".join(quote.split())
        normalized_full = " ".join(full_text.split())
        if normalized_quote and normalized_quote in normalized_full:
            evidence["exact_quote"] = full_text
            repairs.append(f"evidence.{index}.exact_quote:known_block_full_quote_restored")
    return repairs


def _quality_validation(
    candidate: GeneratedClaim,
    validation: dict[str, Any],
    blocks_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    cited = [blocks_by_id.get(str(reference.block_id)) for reference in candidate.evidence]
    cited = [block for block in cited if block is not None]
    assessments = [block.get("source_assessment") or {} for block in cited]
    admissible = [
        assessment
        for assessment in assessments
        if assessment.get("evidence_directness")
        in {EvidenceDirectness.PRIMARY.value, EvidenceDirectness.SECONDARY.value}
        and assessment.get("source_type")
        not in {SourceType.SEO_AGGREGATOR.value, SourceType.PRESS_RELEASE_SYNDICATION.value}
    ]
    clusters = {
        assessment.get("independence_cluster")
        for assessment in assessments
        if assessment.get("independence_cluster")
    }
    checks = {
        "source_assessment_present": bool(assessments) and all(assessments),
        "not_discovery_snippet": bool(cited),
        "not_low_quality_only": bool(admissible),
        "no_pending_source_review": not any(
            assessment.get("needs_review") is True
            or assessment.get("review_status") == "pending"
            for assessment in assessments
        ),
        "policy_retention_has_primary_source": (
            candidate.claim_type not in {ClaimType.POLICY, ClaimType.RETENTION}
            or any(
                assessment.get("source_type")
                in {
                    SourceType.OFFICIAL_POLICY.value,
                    SourceType.OFFICIAL_PRODUCT.value,
                    SourceType.GOVERNMENT.value,
                    SourceType.REGULATORY_FILING.value,
                }
                and assessment.get("evidence_directness") == EvidenceDirectness.PRIMARY.value
                for assessment in assessments
            )
        ),
    }
    result = {
        **validation,
        "source_quality_checks": checks,
        "source_types": sorted(
            {str(assessment.get("source_type")) for assessment in assessments if assessment}
        ),
        "independence_cluster_count": len(clusters),
    }
    if not all(checks.values()):
        result["failure_reasons"] = list(
            dict.fromkeys([*validation.get("failure_reasons", []), *[key for key, passed in checks.items() if not passed]])
        )
        result["gate_status"] = "rejected"
    return result


def _confidence(candidate: GeneratedClaim, validation: dict[str, Any], blocks_by_id: dict[str, dict[str, Any]]) -> Literal["high", "moderate", "low"]:
    assessments = [
        (blocks_by_id.get(str(reference.block_id)) or {}).get("source_assessment") or {}
        for reference in candidate.evidence
    ]
    independent = any(item.get("independence") == Independence.INDEPENDENT.value for item in assessments)
    primary = any(item.get("evidence_directness") == EvidenceDirectness.PRIMARY.value for item in assessments)
    clusters = validation.get("independence_cluster_count", 0)
    if clusters >= 2 and (primary or independent):
        return "high"
    if primary or independent or clusters >= 1:
        return "moderate"
    return "low"


def _repair_claim(
    *,
    candidate: GeneratedClaim,
    validation: dict[str, Any],
    blocks_by_id: dict[str, dict[str, Any]],
    task_id: UUID,
    spec: ResearchRunSpec,
    store: Any,
    provider: LLMProvider,
    policy_decision: dict[str, Any],
    dimension_id: str,
    repair_number: int,
    progress_callback: Callable[[str, dict[str, Any]], None] | None = None,
) -> tuple[GeneratedClaim | None, dict[str, Any]]:
    evidence_blocks = [blocks_by_id[str(item.block_id)] for item in candidate.evidence]
    input_value = {
        "candidate": candidate.model_dump(mode="json"),
        "failure_reasons": validation.get("failure_reasons", []),
        "immutable_evidence": [
            {"block_id": str(block["id"]), "text": block["text"]} for block in evidence_blocks
        ],
    }
    prompt = f"""Repair this proposed Claim after these gates failed:
{json.dumps(validation.get('failure_reasons', []), ensure_ascii=False)}
Return exactly {{"claim": <complete Claim object>, "change_summary": [<short strings>]}}.
Keep evidence, external_id, and status byte-for-byte/field-for-field unchanged.
If qualifiers_grounded failed, remove or narrow only the unsupported qualifier text and record that
change explicitly in change_summary; never change the immutable quote to make a qualifier pass.
Original candidate:
{json.dumps(candidate.model_dump(mode='json'), ensure_ascii=False, separators=(',', ':'))}
Immutable evidence blocks:
{json.dumps(input_value['immutable_evidence'], ensure_ascii=False, separators=(',', ':'))}
"""
    response, _, _ = _model_call(
        task_id=task_id,
        spec=spec,
        store=store,
        provider=provider,
        purpose="research_claim_grounding_repair",
        system_prompt=REPAIR_SYSTEM_PROMPT,
        user_prompt=prompt,
        input_value=input_value,
        input_kind="research_claim_repair_input",
        output_kind="research_claim_repair_model_output",
        filename_stem=f"report-{dimension_id}-repair-{repair_number:02d}-{candidate.external_id}",
        policy_decision=policy_decision,
        max_tokens=12000,
        progress_callback=progress_callback,
        progress_context={"dimension_id": dimension_id, "claim_id": candidate.external_id},
    )
    audit = {"proposal": response.content, "evidence_immutable": False}
    try:
        revised = GeneratedClaim.model_validate(response.content["claim"])
    except (KeyError, TypeError, ValidationError) as error:
        audit["error"] = f"invalid_repair:{str(error)[:800]}"
        return None, audit
    frozen_original = [item.model_dump(mode="json") for item in candidate.evidence]
    frozen_revised = [item.model_dump(mode="json") for item in revised.evidence]
    immutable = (
        revised.external_id == candidate.external_id
        and revised.status == candidate.status
        and frozen_revised == frozen_original
    )
    audit["evidence_immutable"] = immutable
    if not immutable:
        audit["error"] = "repair_changed_protected_identity_or_evidence"
        return None, audit
    return revised, audit


def _counter_review(
    *,
    candidate: GeneratedClaim,
    dimension_id: str,
    counter_blocks: list[dict[str, Any]],
    blocks_by_id: dict[str, dict[str, Any]],
    task_id: UUID,
    spec: ResearchRunSpec,
    store: Any,
    provider: LLMProvider,
    policy_decision: dict[str, Any],
    progress_callback: Callable[[str, dict[str, Any]], None] | None = None,
) -> tuple[GeneratedClaim | None, dict[str, Any]]:
    if not counter_blocks:
        return None, {
            "decision": "insufficient",
            "reason": "no_replayable_counterevidence_limitation_or_change_blocks",
            "supplied_block_ids": [],
        }
    packet = [
        {
            "block_id": str(block["id"]),
            "source_url": block["source_url"],
            "source_intents": block.get("intents", []),
            "text": block["text"],
        }
        for block in counter_blocks
    ]
    input_value = {
        "candidate": candidate.model_dump(mode="json"),
        "counterevidence_blocks": packet,
    }
    prompt = f"""Adversarially review this candidate Claim:
{json.dumps(candidate.model_dump(mode='json'), ensure_ascii=False, separators=(',', ':'))}
Return exactly: decision, revised_claim, rationale_summary, unresolved_questions, blocking_conflicts.
decision must be uphold|qualify|refute|insufficient. revised_claim must be null for uphold or
insufficient; for qualify/refute it must be a complete proposed Claim and may cite the original
evidence plus supplied counterevidence using complete exact quotes.
unresolved_questions is a JSON array of useful open questions or limitations. blocking_conflicts is
a JSON array containing only material contradictions among the acquired sources that remain
unreconciled and would make publication misleading. A future uncertainty, limitation already
expressed in revised_claim, or a useful follow-up question is not a blocking conflict.
Review context blocks (counterevidence, limitations, change history, plus bounded primary context
when available):
{json.dumps(packet, ensure_ascii=False, separators=(',', ':'))}
"""
    response, _, _ = _model_call(
        task_id=task_id,
        spec=spec,
        store=store,
        provider=provider,
        purpose="research_claim_adversarial_counter_review",
        system_prompt=COUNTER_REVIEW_SYSTEM_PROMPT,
        user_prompt=prompt,
        input_value=input_value,
        input_kind="research_counter_review_input",
        output_kind="research_counter_review_model_output",
        filename_stem=f"report-{dimension_id}-counter-{candidate.external_id}",
        policy_decision=policy_decision,
        max_tokens=12000,
        progress_callback=progress_callback,
        progress_context={"dimension_id": dimension_id, "claim_id": candidate.external_id},
    )
    value = response.content
    decision = str(value.get("decision", "")).lower()
    unresolved_questions = value.get("unresolved_questions") or []
    if isinstance(unresolved_questions, str):
        unresolved_questions = [unresolved_questions]
    elif not isinstance(unresolved_questions, list):
        unresolved_questions = [str(unresolved_questions)]
    blocking_conflicts = value.get("blocking_conflicts") or []
    if isinstance(blocking_conflicts, str):
        blocking_conflicts = [blocking_conflicts]
    elif not isinstance(blocking_conflicts, list):
        blocking_conflicts = [str(blocking_conflicts)]
    audit = {
        "decision": decision,
        "rationale_summary": value.get("rationale_summary"),
        "unresolved_questions": unresolved_questions,
        "blocking_conflicts": blocking_conflicts,
        "supplied_block_ids": [item["block_id"] for item in packet],
    }
    if decision == "uphold":
        return candidate, audit
    if decision == "insufficient":
        return None, audit
    if decision not in {"qualify", "refute"}:
        audit["error"] = "invalid_counter_review_decision"
        return None, audit
    raw_revised = value.get("revised_claim")
    normalizations: list[str] = []
    if isinstance(raw_revised, dict):
        raw_revised = dict(raw_revised)
        returned_id = raw_revised.get("external_id")
        if (
            isinstance(returned_id, str)
            and returned_id != candidate.external_id
            and returned_id.startswith(candidate.external_id)
        ):
            raw_revised["external_id"] = candidate.external_id
            normalizations.append("external_id:revision_suffix_removed")
        normalized_batch, batch_repairs = normalize_model_payload(
            {
                "claims": [raw_revised],
                "generation_notes": [],
                "omitted_uncertain_topics": [],
            }
        )
        raw_revised = normalized_batch["claims"][0]
        normalizations.extend(batch_repairs)
        normalizations.extend(
            _restore_truncated_quotes_for_known_blocks(raw_revised, blocks_by_id)
        )
    if normalizations:
        audit["normalizations"] = normalizations
    try:
        revised = GeneratedClaim.model_validate(raw_revised)
    except ValidationError as error:
        audit["error"] = f"invalid_revised_claim:{str(error)[:800]}"
        return None, audit
    if revised.external_id != candidate.external_id or revised.status != "proposed":
        audit["error"] = "counter_review_changed_claim_identity_or_status"
        return None, audit
    validation = validate_candidate(
        revised,
        blocks_by_id,
        lambda artifact_id: store.load_artifact_bytes(task_id, artifact_id),
    )
    validation = _quality_validation(revised, validation, blocks_by_id)
    audit["revised_validation"] = validation
    if validation["gate_status"] == "repair":
        repaired, repair_audit = _repair_claim(
            candidate=revised,
            validation=validation,
            blocks_by_id=blocks_by_id,
            task_id=task_id,
            spec=spec,
            store=store,
            provider=provider,
            policy_decision=policy_decision,
            dimension_id=dimension_id,
            repair_number=1,
            progress_callback=progress_callback,
        )
        audit["post_review_repair"] = repair_audit
        if repaired is not None:
            repaired_validation = validate_candidate(
                repaired,
                blocks_by_id,
                lambda artifact_id: store.load_artifact_bytes(task_id, artifact_id),
            )
            repaired_validation = _quality_validation(
                repaired, repaired_validation, blocks_by_id
            )
            audit["post_review_revalidation"] = repaired_validation
            if repaired_validation["gate_status"] == "passed":
                return repaired, audit
    if validation["gate_status"] != "passed":
        return None, audit
    return revised, audit


def _translation_review(
    *,
    candidate: GeneratedClaim,
    dimension_id: str,
    blocks_by_id: dict[str, dict[str, Any]],
    task_id: UUID,
    spec: ResearchRunSpec,
    store: Any,
    provider: LLMProvider,
    policy_decision: dict[str, Any],
    progress_callback: Callable[[str, dict[str, Any]], None] | None = None,
) -> tuple[GeneratedClaim | None, dict[str, Any]]:
    """Require a separately audited semantic-equivalence decision for translated Claims."""

    current = candidate
    attempts: list[dict[str, Any]] = []
    evidence = [
        {
            "block_id": str(reference.block_id),
            "relation": reference.relation,
            "exact_quote": reference.exact_quote,
            "source_url": blocks_by_id[str(reference.block_id)]["source_url"],
        }
        for reference in candidate.evidence
    ]
    for attempt in range(1, 4):
        input_value = {
            "target_language": spec.language,
            "target_statement": current.statement,
            "source_language_statement": current.source_language_statement,
            "subject": current.subject,
            "qualifiers": current.qualifiers,
            "evidence": evidence,
        }
        prompt = f"""Verify target-language fidelity for this proposed Claim.
Return exactly: equivalent (boolean), issue_codes (array of short strings), review_summary
(short string), corrected_statement (string or null).
Target language: {spec.language}
Target statement: {current.statement}
Source-language statement: {current.source_language_statement}
Subject: {current.subject}
Qualifiers: {json.dumps(current.qualifiers, ensure_ascii=False)}
Evidence:
{json.dumps(evidence, ensure_ascii=False, separators=(',', ':'))}
"""
        response, _, _ = _model_call(
            task_id=task_id,
            spec=spec,
            store=store,
            provider=provider,
            purpose="research_claim_translation_fidelity_review",
            system_prompt=TRANSLATION_REVIEW_SYSTEM_PROMPT,
            user_prompt=prompt,
            input_value=input_value,
            input_kind="research_translation_review_input",
            output_kind="research_translation_review_model_output",
            filename_stem=f"report-{dimension_id}-translation-{candidate.external_id}-{attempt:02d}",
            policy_decision=policy_decision,
            max_tokens=8000,
            progress_callback=progress_callback,
            progress_context={"dimension_id": dimension_id, "claim_id": candidate.external_id},
        )
        value = response.content
        issue_codes = value.get("issue_codes") or []
        if isinstance(issue_codes, str):
            issue_codes = [issue_codes]
        row = {
            "attempt": attempt,
            "equivalent": value.get("equivalent") is True,
            "issue_codes": issue_codes,
            "review_summary": value.get("review_summary"),
            "from_statement": current.statement,
        }
        if value.get("equivalent") is True:
            attempts.append(row)
            return current, {"status": "passed", "attempts": attempts}
        corrected = value.get("corrected_statement")
        if not isinstance(corrected, str) or not corrected.strip():
            row["error"] = "non_equivalent_without_corrected_statement"
            attempts.append(row)
            return None, {"status": "failed", "attempts": attempts}
        corrected = " ".join(corrected.split())
        row["corrected_statement"] = corrected
        attempts.append(row)
        current = GeneratedClaim.model_validate(
            {**current.model_dump(mode="json"), "statement": corrected}
        )
    return None, {
        "status": "failed",
        "attempts": attempts,
        "reason": "corrected target statement did not pass a second equivalence review",
    }


def _claim_answer_row(
    *,
    dimension: Any,
    candidate: GeneratedClaim,
    audit: ClaimAuditRecord,
    blocks_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    evidence = []
    for reference in candidate.evidence:
        block = blocks_by_id[str(reference.block_id)]
        evidence.append(
            {
                "block_id": str(reference.block_id),
                "source_url": block["source_url"],
                "exact_quote": reference.exact_quote,
                "relation": reference.relation,
                "raw_artifact_id": str(block["artifact_id"]),
                "locator": block["locator"],
                "source_assessment": block.get("source_assessment", {}),
            }
        )
    return {
        "claim_id": candidate.external_id,
        "dimension_id": dimension.id,
        "dimension_label": dimension.label,
        "statement": candidate.statement,
        "source_language_statement": candidate.source_language_statement,
        "claim_type": candidate.claim_type.value,
        "qualifiers": candidate.qualifiers,
        "confidence": audit.confidence,
        "counter_review_decision": (audit.counter_review or {}).get("decision"),
        "evidence": evidence,
    }


def _render_markdown(report: FinalResearchReport) -> str:
    status_labels = {
        "verified": "已通过发布门禁",
        "draft_with_gaps": "有证据的草稿（仍有缺口）",
        "blocked_no_verified_claims": "阻塞（没有通过门禁的结论）",
    }
    lines = [
        f"# {report.question}",
        "",
        f"- 截止日期：{report.as_of}",
        f"- 状态：{status_labels[report.status]}",
        f"- 任务 ID：`{report.task_id}`",
        "",
        "## 结论",
        "",
    ]
    if not report.answer:
        lines.append("当前没有主张同时通过证据回放、来源质量和反证审查门禁。")
        lines.append("")
    for item in report.answer:
        lines.extend(
            [
                f"### {item['claim_id']} · {item['dimension_label']}",
                "",
                item["statement"],
                "",
                f"置信度：{item['confidence']}；反证审查：{item['counter_review_decision']}。",
                "",
            ]
        )
        for evidence in item["evidence"]:
            lines.extend(
                [
                    f"- 证据块 `{evidence['block_id']}`（{evidence['relation']}）：[{evidence['source_url']}]({evidence['source_url']})",
                    "",
                    "> " + evidence["exact_quote"].replace("\n", "\n> "),
                    "",
                ]
            )
    lines.extend(["## 反证、冲突与边界", ""])
    if report.contradictions_and_boundaries:
        for item in report.contradictions_and_boundaries:
            lines.append(
                f"- `{item['claim_id']}`：{item['decision']} — {item.get('rationale_summary') or '见审计记录'}"
            )
    else:
        lines.append("未发现导致已接纳主张被改写或推翻的反证；这不等于证明反证不存在。")
    lines.extend(["", "## 未解决缺口", ""])
    if report.unresolved_gaps:
        for gap in report.unresolved_gaps:
            lines.append(f"- `{gap.get('dimension_id', 'report')}` {gap.get('kind')}: {gap.get('reason')}")
    else:
        lines.append("发布门禁范围内没有阻塞缺口。")
    lines.extend(["", "## 方法与门禁", ""])
    for item in report.methodology:
        lines.append(f"- {item}")
    lines.extend(["", "## 来源清单", ""])
    for source in report.sources:
        assessment = source.assessment
        lines.append(
            f"- [{source.url}]({source.url}) — {assessment.get('source_type')}, "
            f"{assessment.get('evidence_directness')}, {assessment.get('independence')}"
        )
    return "\n".join(lines).rstrip() + "\n"


def _claim_failure_reason(audit: ClaimAuditRecord) -> str:
    grounding = audit.grounding_validation.get("failure_reasons", [])
    if grounding:
        return ", ".join(grounding)
    counter = audit.counter_review or {}
    if counter.get("error"):
        return str(counter["error"])
    for key in ("post_review_revalidation", "revised_validation", "final_validation"):
        failures = (counter.get(key) or {}).get("failure_reasons", [])
        if failures:
            return f"counter_review_{key}: {', '.join(failures)}"
    translation = audit.translation_review or {}
    if translation.get("reason"):
        return str(translation["reason"])
    if counter.get("reason"):
        return str(counter["reason"])
    return "Claim did not pass the report publication gates."


def _claim_gap_records(audits: list[ClaimAuditRecord]) -> list[dict[str, Any]]:
    accepted_dimension_ids = {
        audit.dimension_id for audit in audits if audit.outcome == "accepted"
    }
    return [
        {
            "dimension_id": audit.dimension_id,
            "kind": audit.outcome,
            "reason": _claim_failure_reason(audit),
            "blocking": audit.dimension_id not in accepted_dimension_ids,
            "claim_id": audit.original_candidate.get("external_id"),
        }
        for audit in audits
        if audit.outcome != "accepted"
    ]


def _finalize_generation_gaps(
    gaps: list[dict[str, Any]], audits: list[ClaimAuditRecord]
) -> list[dict[str, Any]]:
    """An invalid sibling output is nonblocking once its dimension has a verified Claim."""

    accepted_dimension_ids = {
        audit.dimension_id for audit in audits if audit.outcome == "accepted"
    }
    return [
        {
            **gap,
            "blocking": (
                False
                if gap.get("dimension_id") in accepted_dimension_ids
                else gap.get("blocking", True)
            ),
        }
        for gap in gaps
    ]


def _conflict_gap_records(audits: list[ClaimAuditRecord]) -> list[dict[str, Any]]:
    """Keep semantically reviewed but still-open conflicts out of verified reports."""

    return [
        {
            "dimension_id": audit.dimension_id,
            "kind": "key_conflict_unresolved",
            "reason": "; ".join(
                str(item) for item in (audit.counter_review or {}).get("blocking_conflicts", [])
            ),
            "blocking": True,
            "claim_id": (
                audit.final_candidate.get("external_id")
                if audit.final_candidate
                else audit.original_candidate.get("external_id")
            ),
        }
        for audit in audits
        if (audit.counter_review or {}).get("decision") in {"qualify", "refute"}
        and (audit.counter_review or {}).get("blocking_conflicts")
    ]


def _deterministic_verbatim_claim(
    *,
    dimension_blocks: list[dict[str, Any]],
    spec: ResearchRunSpec,
    dimension_keywords: list[str],
    external_id: str,
) -> GeneratedClaim | None:
    """Build one auditable fallback candidate without inventing or paraphrasing facts."""

    subject_terms = list(
        dict.fromkeys(
            [
                *spec.subject_entities,
                *spec.required_document_identity_terms,
            ]
        )
    )
    if not subject_terms:
        return None
    for block in dimension_blocks:
        text = str(block.get("text", "")).strip()
        if len(text) < 20:
            continue
        segments = [
            item.strip()
            for item in re.split(r"(?<=[.!?。！？])\s+", text)
            if len(item.strip()) >= 20
        ]
        candidates = segments or [text]
        quote = next(
            (
                item
                for item in candidates
                if any(term.casefold() in item.casefold() for term in subject_terms if term.strip())
            ),
            None,
        )
        if quote is None:
            continue
        subject = next(
            (
                term
                for term in subject_terms
                if term.strip() and term.casefold() in quote.casefold()
            ),
            None,
        )
        if not subject:
            continue
        return GeneratedClaim(
            external_id=external_id,
            statement=quote,
            source_language_statement=quote,
            claim_type=ClaimType.CAPABILITY,
            subject=subject,
            qualifiers=[],
            materiality="material",
            model_confidence=0.5,
            status="proposed",
            evidence=[
                {
                    "block_id": block["id"],
                    "exact_quote": quote,
                    "relation": "supports",
                }
            ],
        )
    return None


def _generation_failure_gap(
    *,
    dimension: Any,
    validation_feedback: str | None,
    last_normalized: dict[str, Any] | None,
    explicit_evidence_abstention: bool,
) -> dict[str, Any]:
    if explicit_evidence_abstention:
        payload = last_normalized or {}
        return {
            "dimension_id": dimension.id,
            "kind": "claim_generation_abstained_no_supported_claim",
            "reason": json.dumps(
                {
                    "generation_notes": payload.get("generation_notes", []),
                    "omitted_uncertain_topics": payload.get(
                        "omitted_uncertain_topics", []
                    ),
                },
                ensure_ascii=False,
            ),
            "blocking": dimension.importance != "medium",
        }
    return {
        "dimension_id": dimension.id,
        "kind": "claim_generation_invalid_after_retry",
        "reason": validation_feedback or "Claim generation failed validation.",
        "blocking": True,
    }


@dataclass(slots=True)
class _DimensionGenerationResult:
    dimension: Any
    batch: GeneratedClaimBatch | None
    gaps: list[dict[str, Any]]


def _generate_report_dimension(
    *,
    dimension: Any,
    dimension_blocks: list[dict[str, Any]],
    external_id_start: int,
    spec: ResearchRunSpec,
    store: Any,
    task_id: UUID,
    provider: LLMProvider,
    policy_decision: dict[str, Any],
    evidence_packet_id: UUID,
    progress_callback: Callable[[str, dict[str, Any]], None] | None,
) -> _DimensionGenerationResult:
    gaps: list[dict[str, Any]] = []
    if progress_callback is not None:
        progress_callback(
            "dimension_generation_started",
            {
                "dimension_id": dimension.id,
                "dimension_label": dimension.label,
                "block_count": len(dimension_blocks),
            },
        )
    if not dimension_blocks:
        gaps.append(
            {
                "dimension_id": dimension.id,
                "kind": "no_report_evidence_packet",
                "reason": "No replayable, bounded evidence block was suitable for Claim generation.",
                "blocking": True,
            }
        )
        return _DimensionGenerationResult(dimension=dimension, batch=None, gaps=gaps)

    batch: GeneratedClaimBatch | None = None
    validation_feedback: str | None = None
    last_normalized: dict[str, Any] | None = None
    last_repairs: list[str] = []
    for generation_attempt in range(1, 3):
        user_prompt, input_value = _claim_prompt(
            spec=spec,
            dimension=dimension,
            blocks=dimension_blocks,
            external_id_start=external_id_start,
            validation_feedback=validation_feedback,
        )
        response, _, _ = _model_call(
            task_id=task_id,
            spec=spec,
            store=store,
            provider=provider,
            purpose="research_dimension_claim_generation",
            system_prompt=CLAIM_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            input_value=input_value,
            input_kind="research_claim_generation_input",
            output_kind="research_claim_generation_model_output",
            filename_stem=f"report-{dimension.id}-generation-{generation_attempt:02d}",
            policy_decision=policy_decision,
            max_tokens=12000,
            parent_artifact_id=evidence_packet_id,
            progress_callback=progress_callback,
            progress_context={"dimension_id": dimension.id, "stage": "claim_generation"},
        )
        try:
            normalized, repairs = normalize_model_payload(response.content)
            last_normalized = normalized
            last_repairs = repairs
            repairs.extend(_anchor_missing_evidence_block_ids(normalized, dimension_blocks))
            claims = normalized.get("claims", [])
            for offset, claim in enumerate(claims):
                expected_id = f"F4-A{external_id_start + offset:03d}"
                if claim.get("external_id") != expected_id:
                    claim["external_id"] = expected_id
                    repairs.append(f"claims.{offset}.external_id:deterministic_assignment")
            batch = GeneratedClaimBatch.model_validate(normalized)
            if len(batch.claims) > spec.report_max_claims_per_dimension:
                raise ValueError("model returned more Claims than the dimension limit")
            if repairs:
                store.save_json(
                    task_id=task_id,
                    artifact_kind="research_claim_generation_normalization",
                    filename=f"report-{dimension.id}-generation-{generation_attempt:02d}-normalization.json",
                    value={"repairs": repairs, "normalized_payload": normalized},
                    sensitivity=spec.sensitivity,
                    parent_artifact_id=evidence_packet_id,
                )
        except (ValidationError, ValueError) as error:
            validation_feedback = str(error)[:1600]
            batch = None
            continue
        break

    if batch is None:
        valid_claims: list[GeneratedClaim] = []
        invalid_claims: list[dict[str, Any]] = []
        if last_normalized is not None:
            for claim_index, raw_claim in enumerate(last_normalized.get("claims", [])):
                if not isinstance(raw_claim, dict):
                    invalid_claims.append(
                        {"claim_index": claim_index, "error": "claim is not an object"}
                    )
                    continue
                candidate_value = dict(raw_claim)
                candidate_value["external_id"] = (
                    f"F4-A{external_id_start + len(valid_claims):03d}"
                )
                try:
                    valid_claims.append(GeneratedClaim.model_validate(candidate_value))
                except ValidationError as error:
                    invalid_claims.append(
                        {"claim_index": claim_index, "error": str(error)[:1600]}
                    )
        if valid_claims:
            batch = GeneratedClaimBatch(
                schema_version=str(last_normalized.get("schema_version", "0.1.0")),
                claims=valid_claims,
                generation_notes=last_normalized.get("generation_notes", []),
                omitted_uncertain_topics=last_normalized.get("omitted_uncertain_topics", []),
            )
            store.save_json(
                task_id=task_id,
                artifact_kind="research_claim_generation_partial_recovery",
                filename=f"report-{dimension.id}-generation-partial-recovery.json",
                value={
                    "repairs": last_repairs,
                    "valid_claim_count": len(valid_claims),
                    "invalid_claims": invalid_claims,
                    "policy": "retain individually valid claims and audit rejected siblings",
                },
                sensitivity=spec.sensitivity,
                parent_artifact_id=evidence_packet_id,
            )
            gaps.append(
                {
                    "dimension_id": dimension.id,
                    "kind": "claim_generation_partial_invalid",
                    "reason": json.dumps(invalid_claims, ensure_ascii=False),
                    "blocking": True,
                }
            )

    explicit_evidence_abstention = bool(
        last_normalized is not None
        and isinstance(last_normalized.get("claims"), list)
        and not last_normalized.get("claims")
    )
    if batch is None and not explicit_evidence_abstention:
        fallback_claim = _deterministic_verbatim_claim(
            dimension_blocks=dimension_blocks,
            spec=spec,
            dimension_keywords=dimension.keywords,
            external_id=f"F4-A{external_id_start:03d}",
        )
        if fallback_claim is not None:
            batch = GeneratedClaimBatch(
                claims=[fallback_claim],
                generation_notes=[
                    "deterministic verbatim fallback used after model generation returned no valid Claim"
                ],
                omitted_uncertain_topics=[],
            )
            store.save_json(
                task_id=task_id,
                artifact_kind="research_claim_generation_deterministic_fallback",
                filename=f"report-{dimension.id}-generation-deterministic-fallback.json",
                value={
                    "reason": validation_feedback or "model returned no valid Claim",
                    "policy": "verbatim evidence candidate; normal gates and reviews still required",
                    "claim": fallback_claim.model_dump(mode="json"),
                },
                sensitivity=spec.sensitivity,
                parent_artifact_id=evidence_packet_id,
            )
    if batch is None:
        gaps.append(
            _generation_failure_gap(
                dimension=dimension,
                validation_feedback=validation_feedback,
                last_normalized=last_normalized,
                explicit_evidence_abstention=explicit_evidence_abstention,
            )
        )
    if progress_callback is not None:
        progress_callback(
            "dimension_generation_completed",
            {
                "dimension_id": dimension.id,
                "claim_count": len(batch.claims) if batch is not None else 0,
                "gap_count": len(gaps),
            },
        )
    return _DimensionGenerationResult(dimension=dimension, batch=batch, gaps=gaps)


def _audit_report_claim(
    *,
    dimension: Any,
    dimension_blocks: list[dict[str, Any]],
    original: GeneratedClaim,
    blocks_by_id: dict[str, dict[str, Any]],
    spec: ResearchRunSpec,
    store: Any,
    task_id: UUID,
    provider: LLMProvider,
    policy_decision: dict[str, Any],
    progress_callback: Callable[[str, dict[str, Any]], None] | None,
) -> ClaimAuditRecord:
    if progress_callback is not None:
        progress_callback(
            "claim_audit_started",
            {"dimension_id": dimension.id, "claim_id": original.external_id},
        )
    candidate = original
    revisions: list[dict[str, Any]] = []
    validation = validate_candidate(
        candidate,
        blocks_by_id,
        lambda artifact_id: store.load_artifact_bytes(task_id, artifact_id),
    )
    validation = _quality_validation(candidate, validation, blocks_by_id)
    for repair_number in range(1, spec.report_claim_repair_attempts + 1):
        if validation["gate_status"] in {"passed", "rejected"}:
            break
        revised, repair_audit = _repair_claim(
            candidate=candidate,
            validation=validation,
            blocks_by_id=blocks_by_id,
            task_id=task_id,
            spec=spec,
            store=store,
            provider=provider,
            policy_decision=policy_decision,
            dimension_id=dimension.id,
            repair_number=repair_number,
            progress_callback=progress_callback,
        )
        revisions.append(
            {
                "revision_number": repair_number,
                "from_candidate": candidate.model_dump(mode="json"),
                **repair_audit,
            }
        )
        if revised is None:
            break
        candidate = revised
        validation = validate_candidate(
            candidate,
            blocks_by_id,
            lambda artifact_id: store.load_artifact_bytes(task_id, artifact_id),
        )
        validation = _quality_validation(candidate, validation, blocks_by_id)
        revisions[-1]["revalidation"] = validation
    if validation["gate_status"] != "passed":
        result = ClaimAuditRecord(
            dimension_id=dimension.id,
            original_candidate=original.model_dump(mode="json"),
            revisions=revisions,
            grounding_validation=validation,
            outcome=("repair_exhausted" if validation["gate_status"] == "repair" else "rejected"),
        )
    else:
        counter_blocks = [
            block
            for block in dimension_blocks
            if set(block.get("intents", []))
            & {"counterevidence", "limitation", "change_history"}
        ]
        primary_context_blocks = [
            block
            for block in dimension_blocks
            if (block.get("source_assessment") or {}).get("evidence_directness")
            == EvidenceDirectness.PRIMARY.value
            and block not in counter_blocks
        ][:3]
        reviewed_candidate, counter_audit = _counter_review(
            candidate=candidate,
            dimension_id=dimension.id,
            counter_blocks=[*counter_blocks, *primary_context_blocks],
            blocks_by_id=blocks_by_id,
            task_id=task_id,
            spec=spec,
            store=store,
            provider=provider,
            policy_decision=policy_decision,
            progress_callback=progress_callback,
        )
        if reviewed_candidate is None:
            result = ClaimAuditRecord(
                dimension_id=dimension.id,
                original_candidate=original.model_dump(mode="json"),
                revisions=revisions,
                grounding_validation=validation,
                counter_review=counter_audit,
                outcome="counter_review_failed",
            )
        else:
            final_validation = validate_candidate(
                reviewed_candidate,
                blocks_by_id,
                lambda artifact_id: store.load_artifact_bytes(task_id, artifact_id),
            )
            final_validation = _quality_validation(
                reviewed_candidate, final_validation, blocks_by_id
            )
            if final_validation["gate_status"] != "passed":
                counter_audit["final_validation"] = final_validation
                result = ClaimAuditRecord(
                    dimension_id=dimension.id,
                    original_candidate=original.model_dump(mode="json"),
                    revisions=revisions,
                    grounding_validation=final_validation,
                    counter_review=counter_audit,
                    outcome="counter_review_failed",
                )
            else:
                translated_candidate, translation_audit = _translation_review(
                    candidate=reviewed_candidate,
                    dimension_id=dimension.id,
                    blocks_by_id=blocks_by_id,
                    task_id=task_id,
                    spec=spec,
                    store=store,
                    provider=provider,
                    policy_decision=policy_decision,
                    progress_callback=progress_callback,
                )
                if translated_candidate is None:
                    result = ClaimAuditRecord(
                        dimension_id=dimension.id,
                        original_candidate=original.model_dump(mode="json"),
                        revisions=revisions,
                        grounding_validation=final_validation,
                        counter_review=counter_audit,
                        translation_review=translation_audit,
                        outcome="translation_review_failed",
                    )
                else:
                    result = ClaimAuditRecord(
                        dimension_id=dimension.id,
                        original_candidate=original.model_dump(mode="json"),
                        revisions=revisions,
                        final_candidate=translated_candidate.model_dump(mode="json"),
                        grounding_validation=final_validation,
                        counter_review=counter_audit,
                        translation_review=translation_audit,
                        outcome="accepted",
                        confidence=_confidence(
                            reviewed_candidate, final_validation, blocks_by_id
                        ),
                    )
    if progress_callback is not None:
        progress_callback(
            "claim_audit_completed",
            {
                "dimension_id": dimension.id,
                "claim_id": original.external_id,
                "outcome": result.outcome,
            },
        )
    return result


def _run_parallel_report_dimensions(
    *,
    spec: ResearchRunSpec,
    plan: ResearchPlan,
    packets: dict[str, list[dict[str, Any]]],
    blocks_by_id: dict[str, dict[str, Any]],
    store: Any,
    task_id: UUID,
    provider: LLMProvider,
    policy_decision: dict[str, Any],
    evidence_packet_id: UUID,
    progress_callback: Callable[[str, dict[str, Any]], None],
) -> tuple[list[ClaimAuditRecord], list[dict[str, Any]]]:
    worker_count = min(spec.report_max_parallel_dimensions, len(plan.dimensions))
    generation_by_dimension: dict[str, _DimensionGenerationResult] = {}
    with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="report-generate") as pool:
        futures = {
            pool.submit(
                _generate_report_dimension,
                dimension=dimension,
                dimension_blocks=packets.get(dimension.id, []),
                external_id_start=(index * spec.report_max_claims_per_dimension) + 1,
                spec=spec,
                store=store,
                task_id=task_id,
                provider=provider,
                policy_decision=policy_decision,
                evidence_packet_id=evidence_packet_id,
                progress_callback=progress_callback,
            ): dimension.id
            for index, dimension in enumerate(plan.dimensions)
        }
        for future in as_completed(futures):
            result = future.result()
            generation_by_dimension[result.dimension.id] = result

    ordered_generations = [generation_by_dimension[item.id] for item in plan.dimensions]
    gaps = [gap for item in ordered_generations for gap in item.gaps]
    claim_jobs = [
        (item.dimension, candidate)
        for item in ordered_generations
        if item.batch is not None
        for candidate in item.batch.claims
    ]
    audits_by_id: dict[str, ClaimAuditRecord] = {}
    if claim_jobs:
        with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="report-audit") as pool:
            futures = {
                pool.submit(
                    _audit_report_claim,
                    dimension=dimension,
                    dimension_blocks=packets.get(dimension.id, []),
                    original=candidate,
                    blocks_by_id=blocks_by_id,
                    spec=spec,
                    store=store,
                    task_id=task_id,
                    provider=provider,
                    policy_decision=policy_decision,
                    progress_callback=progress_callback,
                ): candidate.external_id
                for dimension, candidate in claim_jobs
            }
            for future in as_completed(futures):
                audit = future.result()
                external_id = (
                    audit.final_candidate or audit.original_candidate
                ).get("external_id", futures[future])
                audits_by_id[str(external_id)] = audit
    audits = [audits_by_id[candidate.external_id] for _, candidate in claim_jobs]
    for dimension in plan.dimensions:
        dimension_audits = [item for item in audits if item.dimension_id == dimension.id]
        progress_callback(
            "dimension_completed",
            {
                "dimension_id": dimension.id,
                "accepted_claim_count": sum(item.outcome == "accepted" for item in dimension_audits),
                "rejected_claim_count": sum(item.outcome != "accepted" for item in dimension_audits),
            },
        )
    return audits, gaps


def run_report_closure(
    *,
    spec: ResearchRunSpec,
    plan: ResearchPlan,
    evidence_sources: list[EvidenceSource],
    coverage: list[DimensionCoverage],
    stop_decision: StopDecision,
    store: Any,
    task_id: UUID,
    provider: LLMProvider,
    parent_artifact_id: UUID,
    progress_callback: Callable[[str, dict[str, Any]], None] | None = None,
) -> ReportClosureResult:
    """Run the bounded report loop without silently promoting or dropping failed Claims."""

    if spec.report_max_parallel_dimensions > 0 and not isinstance(store, _SynchronizedStore):
        store = _SynchronizedStore(store)
    report_started = time.monotonic()
    progress_lock = threading.Lock()
    progress_sequence = 0

    def emit_progress(phase: str, detail: dict[str, Any] | None = None) -> None:
        nonlocal progress_sequence
        with progress_lock:
            progress_sequence += 1
            payload = {
                "sequence": progress_sequence,
                "phase": phase,
                "elapsed_seconds": round(time.monotonic() - report_started, 3),
                **(detail or {}),
            }
            store.append_event(
                task_id,
                "research.report.progress",
                "research-controller",
                payload,
            )
            if progress_callback is not None:
                try:
                    progress_callback(phase, payload)
                except Exception:
                    # UI/logging callbacks cannot invalidate research artifacts.
                    pass

    emit_progress(
        "report_started",
        {
            "dimension_count": len(plan.dimensions),
            "max_parallel_dimensions": spec.report_max_parallel_dimensions,
        },
    )
    sensitivity = Sensitivity(spec.sensitivity)
    decision = decide_model_access(
        ModelAccessRequest(
            sensitivity=sensitivity,
            deployment=ModelDeployment.REMOTE_SHARED,
            sends_raw_content=True,
            task_owner_authorized=spec.owner_authorized,
            data_minimized=True,
        )
    )
    if not decision.allowed:
        raise PermissionError(f"model access denied: {decision.reason_code}")
    policy_decision = decision.model_dump(mode="json")
    all_blocks, blocks_by_url = _load_blocks(
        task_id=task_id, store=store, evidence_sources=evidence_sources
    )
    source_records, assessments_by_url, source_quality_value = _assess_sources(
        spec=spec,
        plan=plan,
        evidence_sources=evidence_sources,
        blocks_by_url=blocks_by_url,
        store=store,
        task_id=task_id,
    )
    source_quality_id, _, _ = store.save_json(
        task_id=task_id,
        artifact_kind="research_source_quality",
        filename="research-source-quality.json",
        value=source_quality_value,
        sensitivity=spec.sensitivity,
        parent_artifact_id=parent_artifact_id,
    )
    packets = _select_evidence_blocks(
        plan=plan,
        all_blocks=all_blocks,
        assessments_by_url=assessments_by_url,
        limit_per_dimension=spec.report_max_blocks_per_dimension,
        identity_terms=[*spec.subject_entities, *spec.required_document_identity_terms],
    )
    evidence_packet_value = {
        "schema_version": "0.1.0",
        "task_id": str(task_id),
        "dimensions": {
            dimension_id: [
                {
                    "block_id": str(block["id"]),
                    "source_url": block["source_url"],
                    "dimension_ids": block.get("dimension_ids", []),
                    "intents": block.get("intents", []),
                    "text": block["text"],
                    "locator": block["locator"],
                    "source_assessment": block.get("source_assessment", {}),
                }
                for block in blocks
            ]
            for dimension_id, blocks in packets.items()
        },
    }
    evidence_packet_id, _, _ = store.save_json(
        task_id=task_id,
        artifact_kind="research_report_evidence_packet",
        filename="research-report-evidence-packet.json",
        value=evidence_packet_value,
        sensitivity=spec.sensitivity,
        parent_artifact_id=source_quality_id,
    )
    emit_progress(
        "evidence_packet_ready",
        {
            "dimension_count": len(packets),
            "block_count": sum(len(items) for items in packets.values()),
        },
    )
    blocks_by_id: dict[str, dict[str, Any]] = {
        str(block["id"]): block for blocks in packets.values() for block in blocks
    }
    audits: list[ClaimAuditRecord] = []
    next_external_id = 1
    generation_gaps: list[dict[str, Any]] = []
    dimensions_to_process = plan.dimensions
    if spec.report_max_parallel_dimensions > 0:
        audits, generation_gaps = _run_parallel_report_dimensions(
            spec=spec,
            plan=plan,
            packets=packets,
            blocks_by_id=blocks_by_id,
            store=store,
            task_id=task_id,
            provider=provider,
            policy_decision=policy_decision,
            evidence_packet_id=evidence_packet_id,
            progress_callback=emit_progress,
        )
        dimensions_to_process = []
    for dimension in dimensions_to_process:
        dimension_started = time.monotonic()
        dimension_blocks = packets.get(dimension.id, [])
        emit_progress(
            "dimension_started",
            {
                "dimension_id": dimension.id,
                "dimension_label": dimension.label,
                "block_count": len(dimension_blocks),
            },
        )
        if not dimension_blocks:
            generation_gaps.append(
                {
                    "dimension_id": dimension.id,
                    "kind": "no_report_evidence_packet",
                    "reason": "No replayable, bounded evidence block was suitable for Claim generation.",
                    "blocking": True,
                }
            )
            continue
        batch: GeneratedClaimBatch | None = None
        validation_feedback: str | None = None
        last_normalized: dict[str, Any] | None = None
        last_repairs: list[str] = []
        for generation_attempt in range(1, 3):
            user_prompt, input_value = _claim_prompt(
                spec=spec,
                dimension=dimension,
                blocks=dimension_blocks,
                external_id_start=next_external_id,
                validation_feedback=validation_feedback,
            )
            response, _, _ = _model_call(
                task_id=task_id,
                spec=spec,
                store=store,
                provider=provider,
                purpose="research_dimension_claim_generation",
                system_prompt=CLAIM_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                input_value=input_value,
                input_kind="research_claim_generation_input",
                output_kind="research_claim_generation_model_output",
                filename_stem=f"report-{dimension.id}-generation-{generation_attempt:02d}",
                policy_decision=policy_decision,
                max_tokens=12000,
                parent_artifact_id=evidence_packet_id,
                progress_callback=emit_progress,
                progress_context={
                    "dimension_id": dimension.id,
                    "stage": "claim_generation",
                },
            )
            try:
                normalized, repairs = normalize_model_payload(response.content)
                last_normalized = normalized
                last_repairs = repairs
                repairs.extend(
                    _anchor_missing_evidence_block_ids(normalized, dimension_blocks)
                )
                claims = normalized.get("claims", [])
                for offset, claim in enumerate(claims):
                    expected_id = f"F4-A{next_external_id + offset:03d}"
                    if claim.get("external_id") != expected_id:
                        claim["external_id"] = expected_id
                        repairs.append(f"claims.{offset}.external_id:deterministic_assignment")
                batch = GeneratedClaimBatch.model_validate(normalized)
                if len(batch.claims) > spec.report_max_claims_per_dimension:
                    raise ValueError("model returned more Claims than the dimension limit")
                if repairs:
                    store.save_json(
                        task_id=task_id,
                        artifact_kind="research_claim_generation_normalization",
                        filename=f"report-{dimension.id}-generation-{generation_attempt:02d}-normalization.json",
                        value={"repairs": repairs, "normalized_payload": normalized},
                        sensitivity=spec.sensitivity,
                        parent_artifact_id=evidence_packet_id,
                    )
            except (ValidationError, ValueError) as error:
                validation_feedback = str(error)[:1600]
                batch = None
                continue
            break
        if batch is None:
            valid_claims: list[GeneratedClaim] = []
            invalid_claims: list[dict[str, Any]] = []
            if last_normalized is not None:
                for claim_index, raw_claim in enumerate(last_normalized.get("claims", [])):
                    if not isinstance(raw_claim, dict):
                        invalid_claims.append(
                            {"claim_index": claim_index, "error": "claim is not an object"}
                        )
                        continue
                    candidate_value = dict(raw_claim)
                    candidate_value["external_id"] = (
                        f"F4-A{next_external_id + len(valid_claims):03d}"
                    )
                    try:
                        valid_claims.append(GeneratedClaim.model_validate(candidate_value))
                    except ValidationError as error:
                        invalid_claims.append(
                            {"claim_index": claim_index, "error": str(error)[:1600]}
                        )
            if valid_claims:
                batch = GeneratedClaimBatch(
                    schema_version=str(last_normalized.get("schema_version", "0.1.0")),
                    claims=valid_claims,
                    generation_notes=last_normalized.get("generation_notes", []),
                    omitted_uncertain_topics=last_normalized.get(
                        "omitted_uncertain_topics", []
                    ),
                )
                recovery_value = {
                    "repairs": last_repairs,
                    "valid_claim_count": len(valid_claims),
                    "invalid_claims": invalid_claims,
                    "policy": "retain individually valid claims and audit rejected siblings",
                }
                store.save_json(
                    task_id=task_id,
                    artifact_kind="research_claim_generation_partial_recovery",
                    filename=f"report-{dimension.id}-generation-partial-recovery.json",
                    value=recovery_value,
                    sensitivity=spec.sensitivity,
                    parent_artifact_id=evidence_packet_id,
                )
                generation_gaps.append(
                    {
                        "dimension_id": dimension.id,
                        "kind": "claim_generation_partial_invalid",
                        "reason": json.dumps(invalid_claims, ensure_ascii=False),
                        "blocking": True,
                    }
                )
        explicit_evidence_abstention = bool(
            last_normalized is not None
            and isinstance(last_normalized.get("claims"), list)
            and not last_normalized.get("claims")
        )
        if batch is None and not explicit_evidence_abstention:
            fallback_claim = _deterministic_verbatim_claim(
                dimension_blocks=dimension_blocks,
                spec=spec,
                dimension_keywords=dimension.keywords,
                external_id=f"F4-A{next_external_id:03d}",
            )
            if fallback_claim is not None:
                batch = GeneratedClaimBatch(
                    claims=[fallback_claim],
                    generation_notes=[
                        "deterministic verbatim fallback used after model generation returned no valid Claim"
                    ],
                    omitted_uncertain_topics=[],
                )
                store.save_json(
                    task_id=task_id,
                    artifact_kind="research_claim_generation_deterministic_fallback",
                    filename=f"report-{dimension.id}-generation-deterministic-fallback.json",
                    value={
                        "reason": validation_feedback or "model returned no valid Claim",
                        "policy": "verbatim evidence candidate; normal gates and reviews still required",
                        "claim": fallback_claim.model_dump(mode="json"),
                    },
                    sensitivity=spec.sensitivity,
                    parent_artifact_id=evidence_packet_id,
                )
        if batch is None:
            generation_gaps.append(
                _generation_failure_gap(
                    dimension=dimension,
                    validation_feedback=validation_feedback,
                    last_normalized=last_normalized,
                    explicit_evidence_abstention=explicit_evidence_abstention,
                )
            )
            continue
        next_external_id += len(batch.claims)
        for candidate in batch.claims:
            original = candidate
            revisions: list[dict[str, Any]] = []
            validation = validate_candidate(
                candidate,
                blocks_by_id,
                lambda artifact_id: store.load_artifact_bytes(task_id, artifact_id),
            )
            validation = _quality_validation(candidate, validation, blocks_by_id)
            for repair_number in range(1, spec.report_claim_repair_attempts + 1):
                if validation["gate_status"] == "passed":
                    break
                if validation["gate_status"] == "rejected":
                    break
                revised, repair_audit = _repair_claim(
                    candidate=candidate,
                    validation=validation,
                    blocks_by_id=blocks_by_id,
                    task_id=task_id,
                    spec=spec,
                    store=store,
                    provider=provider,
                    policy_decision=policy_decision,
                    dimension_id=dimension.id,
                    repair_number=repair_number,
                    progress_callback=emit_progress,
                )
                revisions.append(
                    {
                        "revision_number": repair_number,
                        "from_candidate": candidate.model_dump(mode="json"),
                        **repair_audit,
                    }
                )
                if revised is None:
                    break
                candidate = revised
                validation = validate_candidate(
                    candidate,
                    blocks_by_id,
                    lambda artifact_id: store.load_artifact_bytes(task_id, artifact_id),
                )
                validation = _quality_validation(candidate, validation, blocks_by_id)
                revisions[-1]["revalidation"] = validation
            if validation["gate_status"] != "passed":
                audits.append(
                    ClaimAuditRecord(
                        dimension_id=dimension.id,
                        original_candidate=original.model_dump(mode="json"),
                        revisions=revisions,
                        grounding_validation=validation,
                        outcome=(
                            "repair_exhausted" if validation["gate_status"] == "repair" else "rejected"
                        ),
                    )
                )
                continue
            counter_blocks = [
                block
                for block in dimension_blocks
                if set(block.get("intents", []))
                & {"counterevidence", "limitation", "change_history"}
            ]
            primary_context_blocks = [
                block
                for block in dimension_blocks
                if (block.get("source_assessment") or {}).get("evidence_directness")
                == EvidenceDirectness.PRIMARY.value
                and block not in counter_blocks
            ][:3]
            review_blocks = [*counter_blocks, *primary_context_blocks]
            reviewed_candidate, counter_audit = _counter_review(
                candidate=candidate,
                dimension_id=dimension.id,
                counter_blocks=review_blocks,
                blocks_by_id=blocks_by_id,
                task_id=task_id,
                spec=spec,
                store=store,
                provider=provider,
                policy_decision=policy_decision,
                progress_callback=emit_progress,
            )
            if reviewed_candidate is None:
                audits.append(
                    ClaimAuditRecord(
                        dimension_id=dimension.id,
                        original_candidate=original.model_dump(mode="json"),
                        revisions=revisions,
                        grounding_validation=validation,
                        counter_review=counter_audit,
                        outcome="counter_review_failed",
                    )
                )
                continue
            final_validation = validate_candidate(
                reviewed_candidate,
                blocks_by_id,
                lambda artifact_id: store.load_artifact_bytes(task_id, artifact_id),
            )
            final_validation = _quality_validation(
                reviewed_candidate, final_validation, blocks_by_id
            )
            if final_validation["gate_status"] != "passed":
                counter_audit["final_validation"] = final_validation
                audits.append(
                    ClaimAuditRecord(
                        dimension_id=dimension.id,
                        original_candidate=original.model_dump(mode="json"),
                        revisions=revisions,
                        grounding_validation=final_validation,
                        counter_review=counter_audit,
                        outcome="counter_review_failed",
                    )
                )
                continue
            translated_candidate, translation_audit = _translation_review(
                candidate=reviewed_candidate,
                dimension_id=dimension.id,
                blocks_by_id=blocks_by_id,
                task_id=task_id,
                spec=spec,
                store=store,
                provider=provider,
                policy_decision=policy_decision,
                progress_callback=emit_progress,
            )
            if translated_candidate is None:
                audits.append(
                    ClaimAuditRecord(
                        dimension_id=dimension.id,
                        original_candidate=original.model_dump(mode="json"),
                        revisions=revisions,
                        grounding_validation=final_validation,
                        counter_review=counter_audit,
                        translation_review=translation_audit,
                        outcome="translation_review_failed",
                    )
                )
                continue
            audits.append(
                ClaimAuditRecord(
                    dimension_id=dimension.id,
                    original_candidate=original.model_dump(mode="json"),
                    revisions=revisions,
                    final_candidate=translated_candidate.model_dump(mode="json"),
                    grounding_validation=final_validation,
                    counter_review=counter_audit,
                    translation_review=translation_audit,
                    outcome="accepted",
                    confidence=_confidence(reviewed_candidate, final_validation, blocks_by_id),
                )
            )
        emit_progress(
            "dimension_completed",
            {
                "dimension_id": dimension.id,
                "accepted_claim_count": sum(
                    item.outcome == "accepted" and item.dimension_id == dimension.id
                    for item in audits
                ),
                "rejected_claim_count": sum(
                    item.outcome != "accepted" and item.dimension_id == dimension.id
                    for item in audits
                ),
                "elapsed_seconds_dimension": round(
                    time.monotonic() - dimension_started, 3
                ),
            },
        )
    claim_audit_id, _, _ = store.save_json(
        task_id=task_id,
        artifact_kind="research_claim_audit",
        filename="research-claim-audit.json",
        value={
            "schema_version": "0.1.0",
            "gate_algorithm_version": GATE_ALGORITHM_VERSION,
            "claims": [audit.model_dump(mode="json") for audit in audits],
        },
        sensitivity=spec.sensitivity,
        parent_artifact_id=evidence_packet_id,
    )
    accepted = [audit for audit in audits if audit.outcome == "accepted"]
    rejected = [audit for audit in audits if audit.outcome != "accepted"]
    answer: list[dict[str, Any]] = []
    dimension_by_id = {dimension.id: dimension for dimension in plan.dimensions}
    for audit in accepted:
        assert audit.final_candidate is not None
        candidate = GeneratedClaim.model_validate(audit.final_candidate)
        answer.append(
            _claim_answer_row(
                dimension=dimension_by_id[audit.dimension_id],
                candidate=candidate,
                audit=audit,
                blocks_by_id=blocks_by_id,
            )
        )
    acquisition_gaps = [
        gap.model_dump(mode="json")
        for item in coverage
        for gap in item.gaps
        if gap.blocking
    ]
    generation_gaps = _finalize_generation_gaps(generation_gaps, audits)
    claim_gaps = _claim_gap_records(audits)
    conflict_gaps = _conflict_gap_records(audits)
    unresolved = [*acquisition_gaps, *generation_gaps, *claim_gaps, *conflict_gaps]
    blocking_unresolved = [gap for gap in unresolved if gap.get("blocking", True)]
    if not accepted:
        status: Literal["verified", "draft_with_gaps", "blocked_no_verified_claims"] = (
            "blocked_no_verified_claims"
        )
    elif blocking_unresolved or stop_decision.outcome != StopOutcome.ACQUISITION_SUFFICIENT:
        status = "draft_with_gaps"
    else:
        status = "verified"
    contradictions = [
        {
            "claim_id": audit.final_candidate.get("external_id") if audit.final_candidate else audit.original_candidate.get("external_id"),
            "decision": (audit.counter_review or {}).get("decision"),
            "rationale_summary": (audit.counter_review or {}).get("rationale_summary"),
            "unresolved_questions": (audit.counter_review or {}).get("unresolved_questions", []),
        }
        for audit in audits
        if (audit.counter_review or {}).get("decision") in {"qualify", "refute"}
    ]
    publication_gate = {
        "passed": status == "verified",
        "accepted_claim_count": len(accepted),
        "rejected_claim_count": len(rejected),
        "blocking_gap_count": len(blocking_unresolved),
        "nonblocking_issue_count": len(unresolved) - len(blocking_unresolved),
        "acquisition_outcome": stop_decision.outcome.value,
        "requirements": {
            "all_published_claims_replay": all(
                audit.grounding_validation.get("checks", {}).get("all_locators_replay", False)
                for audit in accepted
            ),
            "all_published_quotes_exact": all(
                audit.grounding_validation.get("checks", {}).get("all_quotes_exact", False)
                for audit in accepted
            ),
            "all_published_claims_source_admissible": all(
                audit.grounding_validation.get("source_quality_checks", {}).get("not_low_quality_only", False)
                for audit in accepted
            ),
            "all_published_claims_counter_reviewed": all(
                (audit.counter_review or {}).get("decision") in {"uphold", "qualify", "refute"}
                for audit in accepted
            ),
            "all_published_claims_translation_reviewed": all(
                (audit.translation_review or {}).get("status") == "passed"
                for audit in accepted
            ),
        },
    }
    report = FinalResearchReport(
        task_id=task_id,
        question=spec.question,
        as_of=str(spec.as_of),
        status=status,
        answer=answer,
        contradictions_and_boundaries=contradictions,
        unresolved_gaps=unresolved,
        sources=source_records,
        methodology=[
            "Discovery snippets are leads only; every cited Claim uses acquired full-text blocks.",
            f"Every cited block is checked with {GATE_ALGORITHM_VERSION} for exact quotation and locator replay.",
            "Source type, directness, independence, conflict risk, and duplicate/upstream clusters are recorded separately.",
            "Every accepted Claim is adversarially reviewed against acquired counterevidence, limitation, and change-history blocks.",
            "Translated Claims receive a separate semantic-fidelity review for terms, acronyms, negation, scope, quantities, and exceptions.",
            "Original model output, gate failures, repair proposals, and revalidation results remain task-scoped audit artifacts.",
            "Rejected candidates remain in the audit; they block publication only when their dimension has no accepted Claim.",
            "The report is assembled deterministically from accepted Claims; unsupported prose is not added by a summary model.",
        ],
        publication_gate=publication_gate,
    )
    final_json_id, _, _ = store.save_json(
        task_id=task_id,
        artifact_kind="final_research_report_json",
        filename="final-research-report.json",
        value=report.model_dump(mode="json"),
        sensitivity=spec.sensitivity,
        parent_artifact_id=claim_audit_id,
    )
    markdown = _render_markdown(report)
    final_markdown_id, _, _ = store.save_artifact(
        task_id=task_id,
        artifact_kind="final_research_report_markdown",
        filename="final-research-report.md",
        data=markdown.encode("utf-8"),
        content_type="text/markdown; charset=utf-8",
        sensitivity=spec.sensitivity,
        parent_artifact_id=final_json_id,
        access_policy={"audience": "task_members", "raw_visible": True},
    )
    closure_value = {
        "schema_version": "0.1.0",
        "task_id": str(task_id),
        "status": status,
        "source_quality_artifact_id": str(source_quality_id),
        "evidence_packet_artifact_id": str(evidence_packet_id),
        "claim_audit_artifact_id": str(claim_audit_id),
        "final_report_json_artifact_id": str(final_json_id),
        "final_report_markdown_artifact_id": str(final_markdown_id),
        "accepted_claim_count": len(accepted),
        "rejected_claim_count": len(rejected),
        "publication_gate": publication_gate,
    }
    closure_id, _, _ = store.save_json(
        task_id=task_id,
        artifact_kind="research_report_closure",
        filename="research-report-closure.json",
        value=closure_value,
        sensitivity=spec.sensitivity,
        parent_artifact_id=final_json_id,
    )
    store.append_event(
        task_id,
        "research.report.completed",
        "research-controller",
        {
            "status": status,
            "accepted_claim_count": len(accepted),
            "rejected_claim_count": len(rejected),
            "closure_artifact_id": str(closure_id),
        },
    )
    emit_progress(
        "report_completed",
        {
            "status": status,
            "accepted_claim_count": len(accepted),
            "rejected_claim_count": len(rejected),
        },
    )
    return ReportClosureResult(
        status=status,
        accepted_claim_count=len(accepted),
        rejected_claim_count=len(rejected),
        source_quality_artifact_id=source_quality_id,
        evidence_packet_artifact_id=evidence_packet_id,
        claim_audit_artifact_id=claim_audit_id,
        final_report_json_artifact_id=final_json_id,
        final_report_markdown_artifact_id=final_markdown_id,
        closure_artifact_id=closure_id,
        final_report=report,
    )


def _retry_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Retry report closure on immutable evidence already stored in one task"
    )
    parser.add_argument("--task-id", type=UUID, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--claim-repair-attempts", type=int, choices=(0, 1, 2))
    parser.add_argument(
        "--use-latest-gate-reassessment",
        action="store_true",
        help="Use the latest task-scoped corrected gate reassessment for report publication status.",
    )
    return parser


def main() -> int:
    from ..environment import load_env_file
    from ..llm import DeepSeekProvider
    from ..task_store import TaskStore

    args = _retry_parser().parse_args()
    load_env_file(Path(".env"))
    with TaskStore() as store:
        spec_values = store.load_json_artifacts(args.task_id, "research_run_spec")
        report_values = store.load_json_artifacts(args.task_id, "research_controller_report")
        if not spec_values or not report_values:
            raise ValueError("task does not contain both research_run_spec and research_controller_report")
        spec = ResearchRunSpec.model_validate(spec_values[-1])
        if args.claim_repair_attempts is not None:
            spec = spec.model_copy(
                update={"report_claim_repair_attempts": args.claim_repair_attempts}
            )
        controller_report = ResearchRunReport.model_validate(report_values[-1])
        report_stop_decision = controller_report.stop_decision
        gate_reassessment_artifact_id: str | None = None
        if args.use_latest_gate_reassessment:
            reassessments = store.load_json_artifacts(
                args.task_id, "research_corrected_gate_reassessment"
            )
            if not reassessments:
                raise ValueError("task does not contain a corrected gate reassessment")
            report_stop_decision = StopDecision.model_validate(
                reassessments[-1]["stop_decision"]
            )
            gate_reassessment_artifact_id = "latest:research_corrected_gate_reassessment"
        provider = DeepSeekProvider(
            api_key=os.environ["DEEPSEEK_API_KEY"],
            base_url=os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
            model=spec.model,
            thinking_enabled=True,
            reasoning_effort="high",
        )
        store.append_event(
            args.task_id,
            "research.report.retry.started",
            "research-controller",
            {
                "prior_report_status": controller_report.report_status,
                "prior_closure_artifact_id": (
                    str(controller_report.report_closure_artifact_id)
                    if controller_report.report_closure_artifact_id
                    else None
                ),
                "model": spec.model,
                "thinking_enabled": True,
                "reasoning_effort": "high",
                "gate_reassessment_artifact_id": gate_reassessment_artifact_id,
            },
        )
        try:
            def cli_progress(phase: str, payload: dict[str, Any]) -> None:
                print(
                    json.dumps(
                        {"event": "research.report.progress", "phase": phase, **payload},
                        ensure_ascii=False,
                        default=str,
                    ),
                    file=sys.stderr,
                    flush=True,
                )

            result = run_report_closure(
                spec=spec,
                plan=controller_report.plan,
                evidence_sources=controller_report.evidence_sources,
                coverage=controller_report.dimension_coverage,
                stop_decision=report_stop_decision,
                store=store,
                task_id=args.task_id,
                provider=provider,
                parent_artifact_id=controller_report.plan_artifact_id,
                progress_callback=cli_progress,
            )
        except Exception as error:
            store.append_event(
                args.task_id,
                "research.report.retry.failed",
                "research-controller",
                {
                    "error_code": getattr(error, "code", type(error).__name__),
                    "error_type": type(error).__name__,
                    "message": str(error)[:1000],
                },
            )
            raise
        retry_value = {
            "schema_version": "0.1.0",
            "task_id": str(args.task_id),
            "prior_report_status": controller_report.report_status,
            "new_report_status": result.status,
            "accepted_claim_count": result.accepted_claim_count,
            "rejected_claim_count": result.rejected_claim_count,
            "closure_artifact_id": str(result.closure_artifact_id),
            "final_report_json_artifact_id": str(result.final_report_json_artifact_id),
            "final_report_markdown_artifact_id": str(result.final_report_markdown_artifact_id),
            "gate_reassessment_artifact_id": gate_reassessment_artifact_id,
        }
        store.save_json(
            task_id=args.task_id,
            artifact_kind="research_report_retry_result",
            filename="research-report-retry-result.json",
            value=retry_value,
            sensitivity=spec.sensitivity,
            parent_artifact_id=result.closure_artifact_id,
        )
    output_value = {**retry_value, "final_report": result.final_report.model_dump(mode="json")}
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(output_value, ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
    print(json.dumps(retry_value, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
