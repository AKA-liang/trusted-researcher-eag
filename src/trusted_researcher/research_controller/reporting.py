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
import unicodedata
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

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
from ..source_quality.cross_language_dedup import (
    CrossLanguageDecisionBatch,
    CrossLanguageDocument,
    build_cross_language_candidates,
    decision_input,
    validated_relation_plans,
)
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
        "dimension_mismatch",
        "cross_dimension_duplicate",
        "latest_update_unverified",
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
    provider: LLMProvider,
    policy_decision: dict[str, Any],
    progress_callback: Callable[[str, dict[str, Any]], None] | None = None,
) -> tuple[list[ReportSourceRecord], dict[str, dict[str, Any]], dict[str, Any]]:
    policy = _domain_policy(spec, plan)
    documents: list[SourceDocument] = []
    source_by_document_id: dict[UUID, EvidenceSource] = {}
    body_text_by_document_id: dict[UUID, str] = {}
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
                "language": source.language_metadata.get("primary_language"),
            },
        )
        documents.append(document)
        source_by_document_id[document.id] = source
        body_text_by_document_id[document.id] = body_text
    cross_language_documents = [
        CrossLanguageDocument(
            source_id=document.id,
            language=str(
                source_by_document_id[document.id].language_metadata.get(
                    "primary_language"
                )
                or "und"
            ),
            title=document.title,
            url=document.normalized_url,
            text=body_text_by_document_id[document.id],
        )
        for document in documents
    ]
    cross_language_candidates = build_cross_language_candidates(
        cross_language_documents
    )
    cross_language_relations = []
    cross_language_decisions: list[dict[str, Any]] = []
    cross_language_status = "not_applicable"
    cross_language_error: str | None = None
    unadjudicated_pairs: list[tuple[str, str]] = []
    if cross_language_candidates:
        cross_language_status = "failed"
        input_value = decision_input(cross_language_candidates)
        try:
            response, _, _ = _model_call(
                task_id=task_id,
                spec=spec,
                store=store,
                provider=provider,
                purpose="cross_language_translation_duplicate_adjudication",
                system_prompt=(
                    "You adjudicate whether public-source documents in different languages "
                    "are translations or semantic duplicates. Use only supplied excerpts. "
                    "Topical overlap is not duplication. Compare every material fact, number, "
                    "date/time scope, negation, exception, attribution, and qualification. "
                    "Return one JSON object with decisions for every candidate. Each decision "
                    "must contain left_source_id, right_source_id, relation "
                    "(translation_duplicate|partial_overlap|distinct|uncertain), confidence, "
                    "facts_match, numbers_match, temporal_scope_match, negation_match, "
                    "qualifications_match, shared_facts, and a concise rationale. Do not "
                    "provide hidden reasoning."
                ),
                user_prompt=json.dumps(input_value, ensure_ascii=False),
                input_value=input_value,
                input_kind="cross_language_dedup_input",
                output_kind="cross_language_dedup_output",
                filename_stem="cross-language-dedup",
                policy_decision=policy_decision,
                max_tokens=6000,
                progress_callback=progress_callback,
                progress_context={
                    "candidate_count": len(cross_language_candidates)
                },
            )
            batch = CrossLanguageDecisionBatch.model_validate(response.content)
            candidate_pairs = {
                (candidate.left_source_id, candidate.right_source_id)
                for candidate in cross_language_candidates
            }
            returned_pairs = {
                (decision.left_source_id, decision.right_source_id)
                for decision in batch.decisions
            } | {
                (decision.right_source_id, decision.left_source_id)
                for decision in batch.decisions
            }
            unadjudicated_pairs = [
                (str(left), str(right))
                for left, right in sorted(
                    (
                        pair
                        for pair in candidate_pairs
                        if pair not in returned_pairs
                    ),
                    key=lambda pair: (str(pair[0]), str(pair[1])),
                )
            ]
            cross_language_relations = validated_relation_plans(
                batch,
                candidate_pairs=candidate_pairs,
            )
            cross_language_decisions = [
                decision.model_dump(mode="json") for decision in batch.decisions
            ]
            cross_language_status = (
                "completed" if not unadjudicated_pairs else "completed_with_gaps"
            )
        except (ModelProviderError, ValidationError, ValueError) as error:
            cross_language_error = (
                f"{getattr(error, 'code', type(error).__name__)}:{str(error)[:1000]}"
            )
    graph = build_source_graph(
        documents,
        additional_relations=cross_language_relations,
    )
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
        "cross_language_deduplication": {
            "status": cross_language_status,
            "candidate_count": len(cross_language_candidates),
            "candidates": [
                {
                    "left_source_id": str(candidate.left_source_id),
                    "right_source_id": str(candidate.right_source_id),
                    "shared_anchors": candidate.shared_anchors,
                    "left_language": candidate.left_language,
                    "right_language": candidate.right_language,
                }
                for candidate in cross_language_candidates
            ],
            "decisions": cross_language_decisions,
            "confirmed_translation_duplicate_count": sum(
                relation.relation_type == "translation_duplicate"
                and relation.review_status == "confirmed"
                for relation in cross_language_relations
            ),
            "unadjudicated_candidate_count": len(unadjudicated_pairs),
            "unadjudicated_pairs": unadjudicated_pairs,
            "error": cross_language_error,
            "policy": (
                "only strict >=0.90 decisions matching facts, numbers, time, "
                "negation, and qualifications merge independence clusters"
            ),
        },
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

    def notify(phase: str, payload: dict[str, Any]) -> None:
        if progress_callback is None:
            return
        try:
            progress_callback(phase, payload)
        except Exception:
            # Observability must not change the research result or kill its
            # heartbeat thread.
            pass

    for attempt in range(1, 3):
        call_started = time.monotonic()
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
        notify(
            "model_call_started",
            {
                **context,
                "purpose": purpose,
                "attempt": attempt,
                "model_run_id": str(model_run_id),
            },
        )
        heartbeat_stop = threading.Event()
        heartbeat_thread: threading.Thread | None = None
        if progress_callback is not None:
            def heartbeat() -> None:
                while not heartbeat_stop.wait(spec.report_progress_heartbeat_seconds):
                    notify(
                        "model_call_heartbeat",
                        {
                            **context,
                            "purpose": purpose,
                            "attempt": attempt,
                            "model_run_id": str(model_run_id),
                            "model_call_elapsed_seconds": round(
                                time.monotonic() - call_started, 3
                            ),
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
            notify(
                "model_call_failed",
                {
                    **context,
                    "purpose": purpose,
                    "attempt": attempt,
                    "model_run_id": str(model_run_id),
                    "error_code": error.code,
                    "model_call_elapsed_seconds": round(
                        time.monotonic() - call_started, 3
                    ),
                },
            )
            diagnostics = error.diagnostics or {}
            failure_id: UUID | None = None
            try:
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
            finally:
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
        except Exception as error:
            error_code = f"unexpected_{type(error).__name__}"
            notify(
                "model_call_failed",
                {
                    **context,
                    "purpose": purpose,
                    "attempt": attempt,
                    "model_run_id": str(model_run_id),
                    "error_code": error_code,
                    "model_call_elapsed_seconds": round(
                        time.monotonic() - call_started, 3
                    ),
                },
            )
            failure_id: UUID | None = None
            try:
                failure_id, _, _ = store.save_json(
                    task_id=task_id,
                    artifact_kind=f"{output_kind}_failure",
                    filename=f"{filename_stem}-attempt-{attempt:02d}-failure.json",
                    value={
                        "error_code": error_code,
                        "exception_type": type(error).__name__,
                        "message": str(error)[:1000],
                        "will_retry": False,
                    },
                    sensitivity=spec.sensitivity,
                    parent_artifact_id=input_id,
                )
            finally:
                store.finish_model_run(
                    task_id=task_id,
                    model_run_id=model_run_id,
                    output_artifact_id=failure_id,
                    latency_ms=(time.monotonic() - call_started) * 1000,
                    input_tokens=None,
                    prompt_cache_hit_tokens=None,
                    prompt_cache_miss_tokens=None,
                    output_tokens=None,
                    total_tokens=None,
                    estimated_cost=None,
                    cost_currency=None,
                    cost_basis=None,
                    error_code=error_code,
                )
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
        notify(
            "model_call_completed",
            {
                **context,
                "purpose": purpose,
                "attempt": attempt,
                "model_run_id": str(model_run_id),
                "model_call_elapsed_seconds": round(
                    time.monotonic() - call_started, 3
                ),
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
    analysis_context: dict[str, Any] | None = None,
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
        "analysis_context": analysis_context or {},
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
The supplied analysis context may identify useful methods, boundaries, conflicts, or rows to
inspect. It is not evidence. Never cite it or turn it into a Claim unless the Claim is independently
supported by the supplied immutable evidence blocks.
Analysis context:
{json.dumps(analysis_context or {}, ensure_ascii=False, separators=(',', ':'))}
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


_ALIGNMENT_STOP_WORDS = {
    "a",
    "an",
    "and",
    "as",
    "at",
    "be",
    "by",
    "for",
    "from",
    "in",
    "is",
    "of",
    "on",
    "or",
    "research",
    "the",
    "to",
    "with",
    "analysis",
    "evidence",
    "information",
    "investigate",
    "identify",
    "assess",
    "evaluate",
    "company",
    "business",
    "情况",
    "研究",
    "分析",
    "信息",
    "证据",
    "调查",
    "评估",
    "公司",
}

_DIMENSION_CONCEPT_FAMILIES: tuple[frozenset[str], ...] = (
    frozenset(
        {
            "constraint",
            "constraints",
            "constrained",
            "limitation",
            "limitations",
            "limited",
            "bottleneck",
            "bottlenecks",
            "shortage",
            "shortages",
            "headwind",
            "headwinds",
            "obstacle",
            "obstacles",
            "challenge",
            "challenges",
            "restriction",
            "restrictions",
            "约束",
            "限制",
            "瓶颈",
            "短缺",
            "阻碍",
            "挑战",
        }
    ),
    frozenset(
        {
            "risk",
            "risks",
            "uncertainty",
            "uncertainties",
            "threat",
            "threats",
            "exposure",
            "downside",
            "风险",
            "不确定性",
            "威胁",
            "下行",
        }
    ),
    frozenset(
        {
            "driver",
            "drivers",
            "driven",
            "catalyst",
            "catalysts",
            "cause",
            "causes",
            "demand",
            "adoption",
            "momentum",
            "驱动",
            "推动",
            "原因",
            "需求",
            "采用",
            "动因",
        }
    ),
    frozenset(
        {
            "competition",
            "competitive",
            "competitor",
            "competitors",
            "rival",
            "rivals",
            "market share",
            "竞争",
            "竞争者",
            "竞品",
            "市场份额",
        }
    ),
)


def _normalized_semantic_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(
        re.findall(r"[^\W_]+", normalized, flags=re.UNICODE)
    )


def _semantic_terms(value: str) -> set[str]:
    normalized = _normalized_semantic_text(value)
    words = {
        word
        for word in normalized.split()
        if word not in _ALIGNMENT_STOP_WORDS and (len(word) > 2 or not word.isascii())
    }
    cjk_runs = re.findall(r"[\u3400-\u9fff]+", normalized)
    for run in cjk_runs:
        for size in (2, 3, 4):
            words.update(
                run[index : index + size]
                for index in range(max(0, len(run) - size + 1))
            )
    return words


def _candidate_semantic_text(candidate: GeneratedClaim) -> str:
    qualifier_text = " ".join(str(item) for item in candidate.qualifiers)
    return " ".join(
        [
            candidate.statement,
            candidate.source_language_statement,
            qualifier_text,
        ]
    )


def _dimension_semantic_text(dimension: Any) -> str:
    return " ".join(
        [
            str(dimension.label),
            str(dimension.research_goal),
            *[str(item) for item in dimension.keywords],
        ]
    )


def _dimension_alignment_scores(
    candidate: GeneratedClaim,
    plan: ResearchPlan,
) -> dict[str, float]:
    """Return deterministic lexical/concept scores without using model judgment."""

    claim_text = _candidate_semantic_text(candidate)
    normalized_claim = _normalized_semantic_text(claim_text)
    claim_terms = _semantic_terms(claim_text)
    dimension_terms = {
        dimension.id: _semantic_terms(_dimension_semantic_text(dimension))
        for dimension in plan.dimensions
    }
    term_frequency: dict[str, int] = defaultdict(int)
    for terms in dimension_terms.values():
        for term in terms:
            term_frequency[term] += 1
    scores: dict[str, float] = {}
    for dimension in plan.dimensions:
        phrases = [
            _normalized_semantic_text(str(dimension.label)),
            *[
                _normalized_semantic_text(str(keyword))
                for keyword in dimension.keywords
            ],
        ]
        phrase_score = sum(
            4.0
            for phrase in set(phrases)
            if phrase and len(phrase) >= 3 and phrase in normalized_claim
        )
        terms = dimension_terms[dimension.id]
        distinctive_overlap = {
            term
            for term in claim_terms & terms
            if term_frequency[term] == 1
        }
        shared_overlap = (claim_terms & terms) - distinctive_overlap
        scores[dimension.id] = (
            phrase_score
            + (2.0 * len(distinctive_overlap))
            + (0.25 * len(shared_overlap))
        )
    return scores


def _required_dimension_concepts(dimension: Any) -> list[frozenset[str]]:
    text = _normalized_semantic_text(_dimension_semantic_text(dimension))
    terms = _semantic_terms(text)
    return [
        family
        for family in _DIMENSION_CONCEPT_FAMILIES
        if any(term in terms or term in text for term in family)
    ]


def _dimension_alignment_failure(
    *,
    candidate: GeneratedClaim,
    dimension: Any,
    plan: ResearchPlan,
) -> dict[str, Any] | None:
    scores = _dimension_alignment_scores(candidate, plan)
    assigned_score = scores.get(dimension.id, 0.0)
    alternatives = {
        dimension_id: score
        for dimension_id, score in scores.items()
        if dimension_id != dimension.id
    }
    best_other_id, best_other_score = max(
        alternatives.items(),
        key=lambda item: (item[1], item[0]),
        default=("", 0.0),
    )
    claim_text = _normalized_semantic_text(_candidate_semantic_text(candidate))
    claim_terms = _semantic_terms(claim_text)
    required_concepts = _required_dimension_concepts(dimension)
    has_required_concept = any(
        term in claim_terms or term in claim_text
        for family in required_concepts
        for term in family
    )
    missing_concepts = (
        [sorted(family) for family in required_concepts]
        if required_concepts and not has_required_concept
        else []
    )
    materially_outscored = (
        best_other_score >= 4.0
        and best_other_score >= assigned_score + 2.0
        and assigned_score < (best_other_score * 0.6)
    )
    no_assigned_cue = assigned_score == 0.0 and best_other_score > 0.0
    if not missing_concepts and not materially_outscored and not no_assigned_cue:
        return None
    return {
        "check": "claim_matches_assigned_research_dimension",
        "assigned_dimension_id": dimension.id,
        "assigned_score": round(assigned_score, 3),
        "best_alternative_dimension_id": best_other_id or None,
        "best_alternative_score": round(best_other_score, 3),
        "missing_required_concept_families": missing_concepts,
        "reason": (
            "the Claim does not express the assigned dimension's material concept"
            if missing_concepts
            else "the Claim is materially better aligned to another research dimension"
        ),
    }


def _claim_duplicate_similarity(
    left: GeneratedClaim,
    right: GeneratedClaim,
) -> float:
    if left.claim_type != right.claim_type:
        return 0.0
    left_subject = _normalized_semantic_text(left.subject)
    right_subject = _normalized_semantic_text(right.subject)
    if left_subject and right_subject and left_subject != right_subject:
        return 0.0

    def comparison_text(candidate: GeneratedClaim, *, translated: bool) -> str:
        statement = (
            candidate.statement
            if translated
            else candidate.source_language_statement
        )
        return _normalized_semantic_text(
            " ".join(
                [
                    statement,
                    candidate.temporal_scope or "",
                    *candidate.qualifiers,
                ]
            )
        )

    def polarity_signature(value: str) -> set[str]:
        families = {
            "negative": {
                "not",
                "no",
                "never",
                "without",
                "failed",
                "failure",
                "未",
                "不",
                "无",
                "没有",
            },
            "increase": {
                "increase",
                "increased",
                "growth",
                "grew",
                "rise",
                "rose",
                "gain",
                "gained",
                "增长",
                "增加",
                "上升",
            },
            "decrease": {
                "decrease",
                "decreased",
                "decline",
                "declined",
                "fall",
                "fell",
                "loss",
                "dropped",
                "下降",
                "减少",
                "下滑",
            },
        }
        terms = _semantic_terms(value)
        return {
            label
            for label, markers in families.items()
            if any(marker in terms or marker in value for marker in markers)
        }

    def text_similarity(left_text: str, right_text: str) -> float:
        if not left_text or not right_text:
            return 0.0
        if polarity_signature(left_text) != polarity_signature(right_text):
            return 0.0
        left_numbers = re.findall(r"[-+]?\d+(?:[.,]\d+)*%?", left_text)
        right_numbers = re.findall(r"[-+]?\d+(?:[.,]\d+)*%?", right_text)
        if left_numbers != right_numbers:
            return 0.0
        if left_text == right_text:
            return 1.0
        left_terms = set(left_text.split())
        right_terms = set(right_text.split())
        union = left_terms | right_terms
        jaccard = len(left_terms & right_terms) / len(union) if union else 0.0
        sequence = SequenceMatcher(
            None, left_text, right_text, autojunk=False
        ).ratio()
        if min(len(left_text), len(right_text)) < 20:
            return 0.0
        return max(jaccard, sequence)

    source_similarity = text_similarity(
        comparison_text(left, translated=False),
        comparison_text(right, translated=False),
    )
    translated_similarity = text_similarity(
        comparison_text(left, translated=True),
        comparison_text(right, translated=True),
    )
    similarity = max(source_similarity, translated_similarity)
    left_blocks = {str(reference.block_id) for reference in left.evidence}
    right_blocks = {str(reference.block_id) for reference in right.evidence}
    if left_blocks and left_blocks == right_blocks and similarity >= 0.82:
        # The same immutable full block plus highly similar wording is strong
        # deterministic evidence of one fact expressed twice.  Polarity,
        # quantities, subject, type, temporal scope, and qualifiers were
        # already checked above.
        return max(0.92, similarity)
    return similarity


def _audit_claim_id(audit: ClaimAuditRecord) -> str:
    return str(
        (audit.final_candidate or audit.original_candidate).get("external_id", "")
    )


def _reject_audit_at_publication(
    audit: ClaimAuditRecord,
    *,
    outcome: Literal[
        "dimension_mismatch",
        "cross_dimension_duplicate",
        "latest_update_unverified",
    ],
    reason: str,
    detail: dict[str, Any],
) -> None:
    validation = dict(audit.grounding_validation)
    failure_reasons = list(validation.get("failure_reasons", []))
    failure_reasons.append(reason)
    validation["failure_reasons"] = list(dict.fromkeys(failure_reasons))
    validation["publication_guard"] = {
        "passed": False,
        "reason": reason,
        **detail,
    }
    audit.grounding_validation = validation
    audit.outcome = outcome


def _apply_deterministic_publication_guards(
    *,
    audits: list[ClaimAuditRecord],
    plan: ResearchPlan,
    coverage: list[DimensionCoverage],
) -> None:
    """Demote mismatched, temporally unsafe, and duplicate Claims without deleting audit data."""

    dimension_by_id = {dimension.id: dimension for dimension in plan.dimensions}
    latest_unverified = {
        item.dimension_id
        for item in coverage
        if any(
            gap.kind.value in {"latest_update_not_checked", "latest_update_stale"}
            for gap in item.gaps
        )
    }
    for audit in audits:
        if audit.outcome != "accepted" or audit.final_candidate is None:
            continue
        candidate = GeneratedClaim.model_validate(audit.final_candidate)
        dimension = dimension_by_id[audit.dimension_id]
        latest_packaging_text = _normalized_semantic_text(
            " ".join(
                [
                    str(dimension.label),
                    str(dimension.research_goal),
                    candidate.statement,
                    candidate.source_language_statement,
                ]
            )
        )
        presents_as_latest = any(
            marker in latest_packaging_text
            for marker in (
                "latest",
                "current development",
                "current status",
                "currently",
                "most recent",
                "up to date",
                "as of",
                "最新",
                "最新进展",
                "当前进展",
                "当前状态",
                "截至",
                "近况",
            )
        )
        if audit.dimension_id in latest_unverified and presents_as_latest:
            matching_gaps = [
                gap.model_dump(mode="json")
                for item in coverage
                if item.dimension_id == audit.dimension_id
                for gap in item.gaps
                if gap.kind.value in {"latest_update_not_checked", "latest_update_stale"}
            ]
            _reject_audit_at_publication(
                audit,
                outcome="latest_update_unverified",
                reason="latest_update_not_verified_for_dimension",
                detail={"coverage_gaps": matching_gaps},
            )
            continue
        failure = _dimension_alignment_failure(
            candidate=candidate,
            dimension=dimension,
            plan=plan,
        )
        if failure is not None:
            _reject_audit_at_publication(
                audit,
                outcome="dimension_mismatch",
                reason="claim_dimension_semantic_mismatch",
                detail=failure,
            )

    published: list[tuple[ClaimAuditRecord, GeneratedClaim]] = []
    accepted = [
        audit
        for audit in audits
        if audit.outcome == "accepted" and audit.final_candidate is not None
    ]
    accepted.sort(
        key=lambda audit: (
            -_dimension_alignment_scores(
                GeneratedClaim.model_validate(audit.final_candidate),
                plan,
            ).get(audit.dimension_id, 0.0),
            _audit_claim_id(audit),
        )
    )
    for audit in accepted:
        candidate = GeneratedClaim.model_validate(audit.final_candidate)
        duplicate: tuple[ClaimAuditRecord, float] | None = None
        for kept_audit, kept_candidate in published:
            if kept_audit.dimension_id == audit.dimension_id:
                continue
            similarity = _claim_duplicate_similarity(candidate, kept_candidate)
            if similarity >= 0.92:
                duplicate = (kept_audit, similarity)
                break
        if duplicate is None:
            published.append((audit, candidate))
            audit.grounding_validation = {
                **audit.grounding_validation,
                "publication_guard": {"passed": True},
            }
            continue
        kept_audit, similarity = duplicate
        _reject_audit_at_publication(
            audit,
            outcome="cross_dimension_duplicate",
            reason="cross_dimension_duplicate_claim",
            detail={
                "duplicate_of_claim_id": _audit_claim_id(kept_audit),
                "duplicate_of_dimension_id": kept_audit.dimension_id,
                "similarity": round(similarity, 4),
                "policy": "one primary published home per fact",
            },
        )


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
    analysis_context: dict[str, Any] | None,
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
        if progress_callback is not None:
            progress_callback(
                "dimension_generation_completed",
                {
                    "dimension_id": dimension.id,
                    "claim_count": 0,
                    "gap_count": len(gaps),
                    "outcome": "no_evidence",
                },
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
            analysis_context=analysis_context,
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
            for claim_index, raw_claim in enumerate(
                last_normalized.get("claims", [])[
                    : spec.report_max_claims_per_dimension
                ]
            ):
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
    analysis_context: dict[str, Any] | None,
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
                analysis_context=analysis_context,
                progress_callback=progress_callback,
            ): dimension
            for index, dimension in enumerate(plan.dimensions)
        }
        for future in as_completed(futures):
            dimension = futures[future]
            try:
                result = future.result()
            except Exception as error:
                progress_callback(
                    "dimension_generation_failed",
                    {
                        "dimension_id": dimension.id,
                        "error_code": type(error).__name__,
                        "message": str(error)[:1000],
                    },
                )
                result = _DimensionGenerationResult(
                    dimension=dimension,
                    batch=None,
                    gaps=[
                        {
                            "dimension_id": dimension.id,
                            "kind": "claim_generation_runtime_failure",
                            "reason": f"{type(error).__name__}: {str(error)[:1000]}",
                            "blocking": True,
                        }
                    ],
                )
            generation_by_dimension[result.dimension.id] = result

    ordered_generations = [generation_by_dimension[item.id] for item in plan.dimensions]
    gaps = [gap for item in ordered_generations for gap in item.gaps]
    claim_jobs = [
        (item.dimension, candidate)
        for item in ordered_generations
        if item.batch is not None
        for candidate in item.batch.claims
    ]
    job_keys = [
        (dimension.id, candidate.external_id) for dimension, candidate in claim_jobs
    ]
    if len(job_keys) != len(set(job_keys)) or len(
        [candidate.external_id for _, candidate in claim_jobs]
    ) != len({candidate.external_id for _, candidate in claim_jobs}):
        raise RuntimeError("parallel report Claim identifiers are not unique")
    audits_by_key: dict[tuple[str, str], ClaimAuditRecord] = {}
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
                ): (dimension, candidate)
                for dimension, candidate in claim_jobs
            }
            for future in as_completed(futures):
                dimension, candidate = futures[future]
                try:
                    audit = future.result()
                except Exception as error:
                    progress_callback(
                        "claim_audit_failed",
                        {
                            "dimension_id": dimension.id,
                            "claim_id": candidate.external_id,
                            "error_code": type(error).__name__,
                            "message": str(error)[:1000],
                        },
                    )
                    audit = ClaimAuditRecord(
                        dimension_id=dimension.id,
                        original_candidate=candidate.model_dump(mode="json"),
                        grounding_validation={
                            "gate_status": "repair",
                            "failure_reasons": [
                                f"claim_audit_runtime_failure:{type(error).__name__}"
                            ],
                        },
                        outcome="repair_exhausted",
                    )
                external_id = str((
                    audit.final_candidate or audit.original_candidate
                ).get("external_id", candidate.external_id))
                audits_by_key[(audit.dimension_id, external_id)] = audit
    audits = [
        audits_by_key[(dimension.id, candidate.external_id)]
        for dimension, candidate in claim_jobs
    ]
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


def _run_report_closure_impl(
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
    analysis_context: dict[str, Any] | None = None,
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
        provider=provider,
        policy_decision=policy_decision,
        progress_callback=progress_callback,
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
        "analysis_context": analysis_context or {},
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
            analysis_context=analysis_context,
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
                analysis_context=analysis_context,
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
    _apply_deterministic_publication_guards(
        audits=audits,
        plan=plan,
        coverage=coverage,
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
    analysis_context: dict[str, Any] | None = None,
    progress_callback: Callable[[str, dict[str, Any]], None] | None = None,
) -> ReportClosureResult:
    """Run report closure with a lifecycle heartbeat and terminal failure event.

    Progress events make a disconnected UI resumable from TaskStore.  They do
    not claim process-level checkpoint recovery; a process crash still requires
    an explicit retry of report closure.
    """

    synchronized_store = (
        store
        if isinstance(store, _SynchronizedStore)
        else _SynchronizedStore(store)
    )
    report_run_id = uuid4()
    lifecycle_started = time.monotonic()
    heartbeat_stop = threading.Event()
    state_lock = threading.Lock()
    state = {"last_phase": "report_initializing", "last_sequence": 0}

    def safe_external_callback(phase: str, payload: dict[str, Any]) -> None:
        with state_lock:
            state["last_phase"] = phase
            if isinstance(payload.get("sequence"), int):
                state["last_sequence"] = payload["sequence"]
        if progress_callback is not None:
            try:
                progress_callback(phase, payload)
            except Exception:
                pass

    def lifecycle_heartbeat() -> None:
        while not heartbeat_stop.wait(spec.report_progress_heartbeat_seconds):
            with state_lock:
                last_phase = str(state["last_phase"])
                last_sequence = int(state["last_sequence"])
            payload = {
                "phase": "report_heartbeat",
                "report_run_id": str(report_run_id),
                "report_elapsed_seconds": round(
                    time.monotonic() - lifecycle_started, 3
                ),
                "last_phase": last_phase,
                "last_sequence": last_sequence,
            }
            try:
                synchronized_store.append_event(
                    task_id,
                    "research.report.progress",
                    "research-controller",
                    payload,
                )
            except Exception:
                pass
            safe_external_callback("report_heartbeat", payload)

    heartbeat_thread = threading.Thread(
        target=lifecycle_heartbeat,
        name=f"report-lifecycle-heartbeat-{str(task_id)[:8]}",
        daemon=True,
    )
    heartbeat_thread.start()
    try:
        return _run_report_closure_impl(
            spec=spec,
            plan=plan,
            evidence_sources=evidence_sources,
            coverage=coverage,
            stop_decision=stop_decision,
            store=synchronized_store,
            task_id=task_id,
            provider=provider,
            parent_artifact_id=parent_artifact_id,
            analysis_context=analysis_context,
            progress_callback=safe_external_callback,
        )
    except Exception as error:
        payload = {
            "phase": "report_failed",
            "report_run_id": str(report_run_id),
            "report_elapsed_seconds": round(time.monotonic() - lifecycle_started, 3),
            "error_code": type(error).__name__,
            "message": str(error)[:1000],
        }
        try:
            synchronized_store.append_event(
                task_id,
                "research.report.progress",
                "research-controller",
                payload,
            )
        except Exception:
            pass
        safe_external_callback("report_failed", payload)
        raise
    finally:
        heartbeat_stop.set()
        heartbeat_thread.join(timeout=1)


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
