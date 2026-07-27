from __future__ import annotations

import json
import re
import threading
import time
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest

from trusted_researcher.acquisition.html_blocks import parse_html_blocks
from trusted_researcher.claim_automation.contracts import GeneratedClaim
from trusted_researcher.llm.base import ModelProviderError, StructuredModelResponse
from trusted_researcher.research_controller.contracts import (
    DimensionCoverage,
    EvidenceSource,
    GapKind,
    QueryIntent,
    ResearchGap,
    ResearchRunSpec,
    StopDecision,
    StopOutcome,
)
from trusted_researcher.research_controller.planner import (
    PlannerDraft,
    materialize_plan,
)
from trusted_researcher.research_controller.reporting import (
    ClaimAuditRecord,
    _anchor_missing_evidence_block_ids,
    _apply_deterministic_publication_guards,
    _claim_gap_records,
    _finalize_generation_gaps,
    _conflict_gap_records,
    _deterministic_verbatim_claim,
    _dimension_relevance_terms,
    _generation_failure_gap,
    _model_call,
    _apply_planned_domain_review,
    _block_score,
    _quality_validation,
    _restore_truncated_quotes_for_known_blocks,
    _translation_review,
    run_report_closure,
)
from trusted_researcher.source_quality.classification import classify_source
from trusted_researcher.source_quality.contracts import (
    DomainPolicy,
    ReviewStatus,
    SourceAccessStatus,
    SourceObservation,
)


RAW_ARTIFACT_ID = UUID("00000000-0000-0000-0000-000000000071")
PARSED_ARTIFACT_ID = UUID("00000000-0000-0000-0000-000000000072")
SOURCE_URL = "https://example.com/privacy"
RAW_BODY = (
    b"<main><p>Example Service policy states that customer data is processed only "
    b"to provide the requested service.</p></main>"
)


def _dimension(label: str, token: str) -> dict[str, Any]:
    return {
        "label": label,
        "research_goal": f"Verify the documented policy boundary for {label}",
        "keywords": [token, "customer data"],
        "required_source_roles": ["official policy", "counterevidence"],
        "importance": "critical",
        "queries": [
            {
                "intent": intent,
                "text": f"Example Service {token} {intent}",
                "source_intent": "official" if intent == "support" else "counterevidence",
                "include_domains": ["example.com"] if intent == "support" else [],
                "exclude_domains": [],
            }
            for intent in ("support", "counterevidence", "limitation", "change_history")
        ],
    }


class MemoryStore:
    def __init__(self, blocks: list[dict[str, Any]]) -> None:
        self.objects: dict[UUID, bytes] = {
            RAW_ARTIFACT_ID: RAW_BODY,
            PARSED_ARTIFACT_ID: json.dumps(blocks).encode("utf-8"),
        }
        self.kinds: dict[str, list[UUID]] = {}
        self.model_run_count = 0
        self.finished_model_run_count = 0

    def save_json(self, *, artifact_kind: str, value: Any, **_: Any) -> tuple[UUID, str, str]:
        artifact_id = uuid4()
        self.objects[artifact_id] = json.dumps(value, default=str).encode("utf-8")
        self.kinds.setdefault(artifact_kind, []).append(artifact_id)
        return artifact_id, str(artifact_id), "0" * 64

    def save_artifact(self, *, artifact_kind: str, data: bytes, **_: Any) -> tuple[UUID, str, str]:
        artifact_id = uuid4()
        self.objects[artifact_id] = data
        self.kinds.setdefault(artifact_kind, []).append(artifact_id)
        return artifact_id, str(artifact_id), "0" * 64

    def load_artifact_bytes(self, _: UUID, artifact_id: UUID) -> bytes:
        return self.objects[artifact_id]

    def start_model_run(self, **_: Any) -> UUID:
        self.model_run_count += 1
        return uuid4()

    def finish_model_run(self, **_: Any) -> None:
        self.finished_model_run_count += 1
        return None

    def append_event(self, *_: Any, **__: Any) -> None:
        return None


class ClosureProvider:
    name = "deepseek"
    model = "deepseek-v4-pro"
    thinking_enabled = True
    reasoning_effort = "high"

    def __init__(self, block: dict[str, Any]) -> None:
        self.block = block
        self._activity_lock = threading.Lock()
        self.active_calls = 0
        self.max_active_calls = 0

    def generate_json(self, *, user_prompt: str, **_: Any) -> StructuredModelResponse:
        with self._activity_lock:
            self.active_calls += 1
            self.max_active_calls = max(self.max_active_calls, self.active_calls)
        # Make overlapping calls observable without materially slowing the suite.
        time.sleep(0.02)
        if user_prompt.startswith("Verify target-language"):
            content = {
                "equivalent": True,
                "issue_codes": [],
                "review_summary": "The target statement preserves the supported meaning.",
                "corrected_statement": None,
            }
        elif user_prompt.startswith("Adversarially review"):
            content = {
                "decision": "uphold",
                "revised_claim": None,
                "rationale_summary": "The supplied boundary evidence does not contradict the Claim.",
                "unresolved_questions": [],
            }
        else:
            match = re.search(r"starting at (F4-A\d{3})", user_prompt)
            assert match
            content = {
                "schema_version": "0.1.0",
                "claims": [
                    {
                        "external_id": match.group(1),
                        "statement": "示例服务的公开政策称，客户数据仅用于提供所请求的服务。",
                        "source_language_statement": self.block["text"],
                        "claim_type": "policy",
                        "subject": "Example Service policy",
                        "temporal_scope": None,
                        "numeric_value": None,
                        "unit": None,
                        "billing_basis": None,
                        "qualifiers": [],
                        "materiality": "material",
                        "model_confidence": 0.9,
                        "status": "proposed",
                        "evidence": [
                            {
                                "block_id": str(self.block["id"]),
                                "exact_quote": self.block["text"],
                                "relation": "supports",
                            }
                        ],
                    }
                ],
                "generation_notes": [],
                "omitted_uncertain_topics": [],
            }
        try:
            return StructuredModelResponse(
                content=content,
                model=self.model,
                request_id="test-request",
                latency_ms=1.0,
                input_tokens=10,
                prompt_cache_hit_tokens=0,
                prompt_cache_miss_tokens=10,
                output_tokens=20,
                total_tokens=30,
                finish_reason="stop",
                thinking_enabled=True,
                reasoning_effort="high",
                reasoning_character_count=20,
            )
        finally:
            with self._activity_lock:
                self.active_calls -= 1


def test_structured_model_call_retries_and_preserves_invalid_output_audit() -> None:
    store = MemoryStore([])

    class FlakyProvider:
        name = "deepseek"
        model = "deepseek-v4-pro"
        thinking_enabled = True
        reasoning_effort = "high"

        def __init__(self) -> None:
            self.calls = 0

        def generate_json(self, **_: Any) -> StructuredModelResponse:
            self.calls += 1
            if self.calls == 1:
                raise ModelProviderError(
                    "invalid_structured_response",
                    "empty final content",
                    raw_content="",
                    diagnostics={
                        "latency_ms": 10.0,
                        "input_tokens": 5,
                        "output_tokens": 100,
                        "total_tokens": 105,
                    },
                )
            return StructuredModelResponse(
                content={"ok": True},
                model=self.model,
                request_id="retry-success",
                latency_ms=1.0,
                input_tokens=5,
                prompt_cache_hit_tokens=0,
                prompt_cache_miss_tokens=5,
                output_tokens=5,
                total_tokens=10,
                finish_reason="stop",
            )

    provider = FlakyProvider()
    spec = ResearchRunSpec(
        question="Does the retry retain an auditable failure?",
        minimum_dimensions=2,
        maximum_dimensions=2,
        maximum_queries=8,
    )
    response, _, _ = _model_call(
        task_id=uuid4(),
        spec=spec,
        store=store,
        provider=provider,
        purpose="test_retry",
        system_prompt="Return JSON.",
        user_prompt="Test.",
        input_value={"test": True},
        input_kind="test_input",
        output_kind="test_output",
        filename_stem="test-retry",
        policy_decision={"allowed": True},
        max_tokens=100,
    )

    assert response.content == {"ok": True}
    assert provider.calls == 2
    assert store.model_run_count == 2
    assert "test_output_failure" in store.kinds


def test_model_call_emits_heartbeats_while_provider_is_still_working() -> None:
    store = MemoryStore([])
    progress_events: list[dict[str, Any]] = []

    class SlowProvider:
        name = "deepseek"
        model = "deepseek-v4-pro"
        thinking_enabled = True
        reasoning_effort = "high"

        def generate_json(self, **_: Any) -> StructuredModelResponse:
            time.sleep(0.05)
            return StructuredModelResponse(
                content={"ok": True},
                model=self.model,
                request_id="slow-success",
                latency_ms=50.0,
                input_tokens=5,
                prompt_cache_hit_tokens=0,
                prompt_cache_miss_tokens=5,
                output_tokens=5,
                total_tokens=10,
                finish_reason="stop",
            )

    spec = ResearchRunSpec(
        question="Does a slow report call remain observable?",
        minimum_dimensions=2,
        maximum_dimensions=2,
        maximum_queries=8,
    ).model_copy(update={"report_progress_heartbeat_seconds": 0.01})
    _model_call(
        task_id=uuid4(),
        spec=spec,
        store=store,
        provider=SlowProvider(),
        purpose="test_heartbeat",
        system_prompt="Return JSON.",
        user_prompt="Test.",
        input_value={"test": True},
        input_kind="test_input",
        output_kind="test_output",
        filename_stem="test-heartbeat",
        policy_decision={"allowed": True},
        max_tokens=100,
        progress_callback=lambda phase, payload: progress_events.append(
            {"phase": phase, **payload}
        ),
    )

    phases = [event["phase"] for event in progress_events]
    assert phases[0] == "model_call_started"
    assert "model_call_heartbeat" in phases
    assert phases[-1] == "model_call_completed"


def test_unexpected_provider_exception_closes_model_run_and_emits_failure() -> None:
    store = MemoryStore([])
    progress_events: list[dict[str, Any]] = []

    class BrokenProvider:
        name = "deepseek"
        model = "deepseek-v4-pro"
        thinking_enabled = True
        reasoning_effort = "high"

        def generate_json(self, **_: Any) -> StructuredModelResponse:
            raise RuntimeError("provider worker crashed")

    spec = ResearchRunSpec(question="Does an unexpected provider failure close cleanly?")
    with pytest.raises(RuntimeError, match="provider worker crashed"):
        _model_call(
            task_id=uuid4(),
            spec=spec,
            store=store,
            provider=BrokenProvider(),
            purpose="test_unexpected_failure",
            system_prompt="Return JSON.",
            user_prompt="Test.",
            input_value={"test": True},
            input_kind="test_input",
            output_kind="test_output",
            filename_stem="test-unexpected-failure",
            policy_decision={"allowed": True},
            max_tokens=100,
            progress_callback=lambda phase, payload: progress_events.append(
                {"phase": phase, **payload}
            ),
        )

    assert store.model_run_count == 1
    assert store.finished_model_run_count == 1
    assert "test_output_failure" in store.kinds
    assert progress_events[-1]["phase"] == "model_call_failed"


def test_missing_block_id_is_reanchored_only_by_unique_complete_quote() -> None:
    payload = {
        "claims": [
            {
                "evidence": [
                    {"exact_quote": "Unique complete block.", "relation": "supports"},
                    {"exact_quote": "Duplicated block.", "relation": "supports"},
                ]
            }
        ]
    }
    blocks = [
        {"id": "block-unique", "text": "Unique complete block."},
        {"id": "block-duplicate-a", "text": "Duplicated block."},
        {"id": "block-duplicate-b", "text": "Duplicated block."},
    ]
    repairs = _anchor_missing_evidence_block_ids(payload, blocks)
    assert payload["claims"][0]["evidence"][0]["block_id"] == "block-unique"
    assert "block_id" not in payload["claims"][0]["evidence"][1]
    assert repairs == [
        "claims.0.evidence.0.block_id:unique_exact_quote_reanchor"
    ]


def test_truncated_quote_is_restored_only_for_its_known_block() -> None:
    claim = {
        "evidence": [
            {
                "block_id": "block-1",
                "exact_quote": "Complete block",
                "relation": "supports",
            },
            {
                "block_id": "block-2",
                "exact_quote": "Unrelated text",
                "relation": "supports",
            },
        ]
    }
    repairs = _restore_truncated_quotes_for_known_blocks(
        claim,
        {
            "block-1": {"text": "Complete block with required full context."},
            "block-2": {"text": "Different immutable block."},
        },
    )
    assert claim["evidence"][0]["exact_quote"] == "Complete block with required full context."
    assert claim["evidence"][1]["exact_quote"] == "Unrelated text"
    assert repairs == ["evidence.0.exact_quote:known_block_full_quote_restored"]


def test_policy_claim_cannot_publish_from_unknown_secondary_mirror_alone() -> None:
    candidate = GeneratedClaim.model_validate(
        {
            "external_id": "F4-A001",
            "statement": "该镜像声称存在一项政策。",
            "source_language_statement": "The mirror states a policy.",
            "claim_type": "policy",
            "subject": "mirror policy",
            "qualifiers": [],
            "materiality": "material",
            "model_confidence": 0.8,
            "status": "proposed",
            "evidence": [
                {
                    "block_id": "00000000-0000-0000-0000-000000000099",
                    "exact_quote": "The mirror states a policy.",
                    "relation": "supports",
                }
            ],
        }
    )
    validation = {"gate_status": "passed", "failure_reasons": []}
    result = _quality_validation(
        candidate,
        validation,
        {
            "00000000-0000-0000-0000-000000000099": {
                "source_assessment": {
                    "source_type": "independent_analysis",
                    "evidence_directness": "secondary",
                    "independence": "unknown",
                    "independence_cluster": "mirror-cluster",
                }
            }
        },
    )
    assert result["gate_status"] == "rejected"
    assert not result["source_quality_checks"]["policy_retention_has_primary_source"]


def test_material_claim_cannot_publish_while_its_only_source_needs_review() -> None:
    candidate = GeneratedClaim.model_validate(
        {
            "external_id": "F4-A002",
            "statement": "该未知发布者声称存在竞争冲击。",
            "source_language_statement": "The unknown publisher claims a competitive impact.",
            "claim_type": "capability",
            "subject": "competitive impact",
            "qualifiers": [],
            "materiality": "material",
            "model_confidence": 0.6,
            "status": "proposed",
            "evidence": [
                {
                    "block_id": "00000000-0000-0000-0000-000000000098",
                    "exact_quote": "The unknown publisher claims a competitive impact.",
                    "relation": "supports",
                }
            ],
        }
    )
    result = _quality_validation(
        candidate,
        {"gate_status": "passed", "failure_reasons": []},
        {
            "00000000-0000-0000-0000-000000000098": {
                "source_assessment": {
                    "source_type": "independent_analysis",
                    "evidence_directness": "secondary",
                    "independence": "unknown",
                    "review_status": "pending",
                    "needs_review": True,
                    "independence_cluster": "unknown-publisher-cluster",
                }
            }
        },
    )

    assert result["gate_status"] == "rejected"
    assert not result["source_quality_checks"]["no_pending_source_review"]


def test_explicit_planned_domain_gets_auditable_automatic_role_review() -> None:
    spec = ResearchRunSpec(
        question="Assess the market impact.",
        minimum_dimensions=2,
        maximum_dimensions=2,
        maximum_queries=8,
    )
    plan = materialize_plan(
        PlannerDraft.model_validate(
            {"dimensions": [_dimension("Impact", "impact"), _dimension("Limits", "limits")]}
        ),
        spec=spec,
        planner_provider="deepseek",
        planner_model="deepseek-v4-pro",
    )
    source = EvidenceSource(
        requested_url="https://example.com/analysis",
        final_url="https://example.com/analysis",
        registrable_domain="example.com",
        query_ids=[plan.dimensions[0].queries[0].id],
        dimension_ids=[plan.dimensions[0].id],
        intents=[QueryIntent.SUPPORT],
        status="fetched",
        replayable_block_count=1,
    )
    pending = classify_source(
        SourceObservation(
            url=source.final_url,
            access_status=SourceAccessStatus.FETCHED,
            discovery_only=False,
        ),
        DomainPolicy(),
    )
    assert pending.needs_review

    reviewed = _apply_planned_domain_review(pending, source=source, plan=plan)
    assert reviewed.review_status == ReviewStatus.AUTO_CONFIRMED
    assert reviewed.needs_review is False
    assert "automatic_role_confirmation_does_not_establish_independence_or_truth" in reviewed.reasons


def test_evidence_selection_prefers_reviewed_admissible_source() -> None:
    pending = {
        "source_url": "https://unknown.example/analysis",
        "text": "impact impact impact",
        "sequence": 1,
        "intents": ["support"],
        "source_assessment": {
            "evidence_directness": "secondary",
            "review_status": "pending",
            "needs_review": True,
        },
    }
    reviewed = {
        "source_url": "https://planned.example/report",
        "text": "impact",
        "sequence": 2,
        "intents": ["support"],
        "source_assessment": {
            "evidence_directness": "secondary",
            "review_status": "auto_confirmed",
            "needs_review": False,
        },
    }
    assert _block_score(reviewed, ["impact"]) < _block_score(pending, ["impact"])


def test_evidence_selection_prefers_subject_relevance_within_same_review_tier() -> None:
    common = {
        "source_assessment": {
            "needs_review": False,
            "review_status": "confirmed",
            "evidence_directness": "primary",
        },
        "intents": ["support"],
        "source_url": "https://example.test/source",
        "sequence": 1,
    }
    irrelevant = {**common, "text": "Taejong Yu, President of an institute."}
    relevant = {
        **common,
        "text": "SK hynix reported strong HBM demand in its quarterly results.",
    }
    assert _block_score(relevant, ["quarterly"], ["SK hynix"]) < _block_score(
        irrelevant, ["quarterly"], ["SK hynix"]
    )


def test_evidence_selection_prefers_substantive_paragraph_over_navigation_list_item() -> None:
    common = {
        "source_assessment": {
            "needs_review": False,
            "review_status": "confirmed",
            "evidence_directness": "primary",
        },
        "intents": ["support"],
        "source_url": "https://example.test/results",
        "sequence": 1,
    }
    navigation = {
        **common,
        "block_type": "list_item",
        "text": "SK hynix financial results PRESS IR quarterly earnings",
    }
    paragraph = {
        **common,
        "block_type": "paragraph",
        "text": "SK hynix stated that stable supply capability is a key competitive advantage.",
    }
    assert _block_score(paragraph, ["competitive"], ["SK hynix"]) < _block_score(
        navigation, ["financial results", "quarterly earnings"], ["SK hynix"]
    )


def test_dimension_relevance_terms_add_auditable_cross_language_finance_aliases() -> None:
    plan = materialize_plan(
        PlannerDraft(
            dimensions=[
                _dimension("投资者关系与业绩电话会议", "风险因素"),
                _dimension("竞争格局", "市场份额"),
            ],
        ),
        spec=ResearchRunSpec(
            question="Investigate market developments.",
            minimum_dimensions=2,
        ),
        planner_provider="test",
        planner_model="test-model",
    )
    terms = _dimension_relevance_terms(plan.dimensions[0])
    assert "financial results" in terms
    assert "investor relations" in terms
    assert "earnings call" in terms
    assert "risk factors" in terms


def test_rejected_candidate_is_nonblocking_only_when_dimension_has_accepted_claim() -> None:
    accepted = ClaimAuditRecord(
        dimension_id="D01",
        original_candidate={"external_id": "F4-A001"},
        final_candidate={"external_id": "F4-A001"},
        grounding_validation={"failure_reasons": []},
        outcome="accepted",
        confidence="moderate",
    )
    extra_rejected = ClaimAuditRecord(
        dimension_id="D01",
        original_candidate={"external_id": "F4-A002"},
        grounding_validation={"failure_reasons": ["qualifiers_grounded"]},
        outcome="repair_exhausted",
    )
    uncovered_rejected = ClaimAuditRecord(
        dimension_id="D02",
        original_candidate={"external_id": "F4-A003"},
        grounding_validation={"failure_reasons": ["subject_present"]},
        outcome="repair_exhausted",
    )
    gaps = _claim_gap_records([accepted, extra_rejected, uncovered_rejected])
    assert gaps[0]["blocking"] is False
    assert gaps[1]["blocking"] is True


def test_partial_generation_error_is_nonblocking_after_dimension_has_accepted_claim() -> None:
    accepted = ClaimAuditRecord(
        dimension_id="D01",
        original_candidate={"external_id": "F4-A001"},
        final_candidate={"external_id": "F4-A001"},
        grounding_validation={"failure_reasons": []},
        outcome="accepted",
        confidence="moderate",
    )
    gaps = _finalize_generation_gaps(
        [
            {"dimension_id": "D01", "kind": "partial_invalid", "blocking": True},
            {"dimension_id": "D02", "kind": "partial_invalid", "blocking": True},
        ],
        [accepted],
    )
    assert gaps[0]["blocking"] is False
    assert gaps[1]["blocking"] is True


def test_unresolved_semantic_conflict_blocks_verified_report_status() -> None:
    audit = ClaimAuditRecord(
        dimension_id="D01",
        original_candidate={"external_id": "F4-A001"},
        final_candidate={"external_id": "F4-A001"},
        grounding_validation={"failure_reasons": []},
        counter_review={
            "decision": "qualify",
            "unresolved_questions": ["Which source will publish the next update?"],
            "blocking_conflicts": ["The effective date still differs across primary sources."],
        },
        outcome="accepted",
        confidence="moderate",
    )
    gaps = _conflict_gap_records([audit])
    assert gaps == [
        {
            "dimension_id": "D01",
            "kind": "key_conflict_unresolved",
            "reason": "The effective date still differs across primary sources.",
            "blocking": True,
            "claim_id": "F4-A001",
        }
    ]


def test_open_follow_up_question_is_not_misclassified_as_key_conflict() -> None:
    audit = ClaimAuditRecord(
        dimension_id="D01",
        original_candidate={"external_id": "F4-A001"},
        final_candidate={"external_id": "F4-A001"},
        grounding_validation={"failure_reasons": []},
        counter_review={
            "decision": "qualify",
            "unresolved_questions": ["Will the trend persist next year?"],
            "blocking_conflicts": [],
        },
        outcome="accepted",
        confidence="moderate",
    )
    assert _conflict_gap_records([audit]) == []


def _publication_guard_claim(
    *,
    external_id: str,
    statement: str,
    source_statement: str | None = None,
    exact_quote: str | None = None,
) -> GeneratedClaim:
    return GeneratedClaim.model_validate(
        {
            "external_id": external_id,
            "statement": statement,
            "source_language_statement": source_statement or statement,
            "claim_type": "capability",
            "subject": "Example issuer",
            "qualifiers": [],
            "materiality": "material",
            "model_confidence": 0.8,
            "status": "proposed",
            "evidence": [
                {
                    "block_id": "00000000-0000-0000-0000-000000000099",
                    "exact_quote": exact_quote or source_statement or statement,
                    "relation": "supports",
                }
            ],
        }
    )


def _publication_guard_audit(
    dimension_id: str,
    claim: GeneratedClaim,
) -> ClaimAuditRecord:
    value = claim.model_dump(mode="json")
    return ClaimAuditRecord(
        dimension_id=dimension_id,
        original_candidate=value,
        final_candidate=value,
        grounding_validation={"gate_status": "passed", "failure_reasons": []},
        counter_review={"decision": "uphold"},
        translation_review={"status": "passed"},
        outcome="accepted",
        confidence="moderate",
    )


def _publication_guard_plan(
    first: dict[str, Any],
    second: dict[str, Any],
) -> Any:
    return materialize_plan(
        PlannerDraft(dimensions=[first, second]),
        spec=ResearchRunSpec(
            question="Investigate the issuer.",
            minimum_dimensions=2,
            maximum_dimensions=2,
        ),
        planner_provider="test",
        planner_model="test-model",
    )


def test_publication_guard_rejects_claim_that_does_not_express_dimension_concept() -> None:
    drivers = {
        **_dimension("Growth Drivers", "demand"),
        "research_goal": "Identify demand, adoption, and other drivers of growth.",
        "keywords": ["demand driver", "adoption"],
    }
    constraints = {
        **_dimension("Growth Constraints", "constraint"),
        "research_goal": "Identify supply constraints, bottlenecks, and limitations on growth.",
        "keywords": ["supply constraint", "capacity bottleneck"],
    }
    plan = _publication_guard_plan(drivers, constraints)
    claim = _publication_guard_claim(
        external_id="F4-A002",
        statement="Example issuer reported that revenue increased during the fiscal year.",
    )
    audit = _publication_guard_audit("D02", claim)

    _apply_deterministic_publication_guards(
        audits=[audit],
        plan=plan,
        coverage=[],
    )

    assert audit.outcome == "dimension_mismatch"
    assert audit.final_candidate == claim.model_dump(mode="json")
    assert "claim_dimension_semantic_mismatch" in audit.grounding_validation[
        "failure_reasons"
    ]
    guard = audit.grounding_validation["publication_guard"]
    assert guard["assigned_dimension_id"] == "D02"
    assert guard["missing_required_concept_families"]


def test_publication_guard_keeps_one_primary_home_for_cross_dimension_duplicate() -> None:
    performance = {
        **_dimension("Revenue Performance", "revenue"),
        "research_goal": "Establish reported revenue performance and growth.",
        "keywords": ["revenue", "reported growth"],
    }
    results = {
        **_dimension("Financial Results", "financial"),
        "research_goal": "Establish reported financial results and revenue.",
        "keywords": ["financial results", "revenue"],
    }
    plan = _publication_guard_plan(performance, results)
    statement = "Example issuer reported that annual revenue increased by 25 percent."
    first = _publication_guard_audit(
        "D01",
        _publication_guard_claim(external_id="F4-A002", statement=statement),
    )
    second = _publication_guard_audit(
        "D02",
        _publication_guard_claim(external_id="F4-A010", statement=statement),
    )

    _apply_deterministic_publication_guards(
        audits=[first, second],
        plan=plan,
        coverage=[],
    )

    assert sum(audit.outcome == "accepted" for audit in (first, second)) == 1
    duplicate = next(
        audit for audit in (first, second) if audit.outcome == "cross_dimension_duplicate"
    )
    kept = next(audit for audit in (first, second) if audit.outcome == "accepted")
    guard = duplicate.grounding_validation["publication_guard"]
    assert guard["duplicate_of_claim_id"] == kept.final_candidate["external_id"]
    assert guard["similarity"] == 1.0
    assert duplicate.final_candidate is not None


def test_publication_guard_catches_near_duplicate_from_same_immutable_block() -> None:
    performance = {
        **_dimension("Revenue Performance", "revenue"),
        "research_goal": "Establish reported revenue performance and growth.",
        "keywords": ["revenue", "reported growth"],
    }
    results = {
        **_dimension("Financial Results", "financial"),
        "research_goal": "Establish reported financial results and revenue.",
        "keywords": ["financial results", "revenue"],
    }
    plan = _publication_guard_plan(performance, results)
    full_quote = (
        "Example issuer reported that annual revenue increased by 25 percent "
        "during the year after stronger product demand."
    )
    first = _publication_guard_audit(
        "D01",
        _publication_guard_claim(
            external_id="F4-A002",
            statement="Example issuer reported annual revenue increased by 25 percent.",
            exact_quote=full_quote,
        ),
    )
    second = _publication_guard_audit(
        "D02",
        _publication_guard_claim(
            external_id="F4-A010",
            statement=(
                "Example issuer reported that annual revenue increased by 25 percent "
                "during the year."
            ),
            exact_quote=full_quote,
        ),
    )

    _apply_deterministic_publication_guards(
        audits=[first, second],
        plan=plan,
        coverage=[],
    )

    assert sum(
        audit.outcome == "cross_dimension_duplicate" for audit in (first, second)
    ) == 1


def test_latest_dimension_cannot_publish_old_fact_when_latest_check_failed() -> None:
    latest = {
        **_dimension("Latest Developments", "latest"),
        "research_goal": "Establish the current status and latest verified developments.",
        "keywords": ["latest update", "current status"],
    }
    history = {
        **_dimension("Historical Context", "history"),
        "research_goal": "Establish material historical context for the issuer.",
        "keywords": ["historical context", "prior period"],
    }
    plan = _publication_guard_plan(latest, history)
    claim = _publication_guard_claim(
        external_id="F4-A001",
        statement="Example issuer reported a product launch during fiscal 2022.",
    )
    audit = _publication_guard_audit("D01", claim)
    coverage = [
        DimensionCoverage(
            dimension_id="D01",
            attempted_intents=list(QueryIntent),
            successful_query_intents=list(QueryIntent),
            discovered_candidate_count=1,
            replayable_source_count=1,
            replayable_block_count=1,
            distinct_domains=["example.com"],
            keyword_hits=["launch"],
            gaps=[
                ResearchGap(
                    dimension_id="D01",
                    kind=GapKind.LATEST_UPDATE_NOT_CHECKED,
                    reason="latest full text was not acquired",
                )
            ],
        )
    ]

    _apply_deterministic_publication_guards(
        audits=[audit],
        plan=plan,
        coverage=coverage,
    )

    assert audit.outcome == "latest_update_unverified"
    assert "latest_update_not_verified_for_dimension" in audit.grounding_validation[
        "failure_reasons"
    ]
    assert audit.grounding_validation["publication_guard"]["coverage_gaps"][0][
        "kind"
    ] == "latest_update_not_checked"


def test_deterministic_verbatim_fallback_uses_replayable_text_without_paraphrase() -> None:
    block_id = UUID("00000000-0000-0000-0000-000000000099")
    quote = "SK hynix reported that HBM demand remained strong during the quarter."
    claim = _deterministic_verbatim_claim(
        dimension_blocks=[
            {
                "id": UUID("00000000-0000-0000-0000-000000000098"),
                "text": "Taejong Yu, President of an unrelated institute.",
            },
            {"id": block_id, "text": quote},
        ],
        spec=ResearchRunSpec(
            question="Investigate SK hynix market developments.",
            subject_entities=["SK hynix"],
        ),
        dimension_keywords=["HBM"],
        external_id="F4-A001",
    )
    assert claim is not None
    assert claim.statement == quote
    assert claim.source_language_statement == quote
    assert claim.subject == "SK hynix"
    assert claim.evidence[0].block_id == block_id
    assert claim.evidence[0].exact_quote == quote


def test_deterministic_verbatim_fallback_refuses_blocks_without_research_subject() -> None:
    claim = _deterministic_verbatim_claim(
        dimension_blocks=[
            {
                "id": UUID("00000000-0000-0000-0000-000000000098"),
                "text": "Taejong Yu, President of an unrelated institute.",
            }
        ],
        spec=ResearchRunSpec(
            question="Investigate SK hynix market developments.",
            required_document_identity_terms=["SK hynix"],
        ),
        dimension_keywords=["official communication"],
        external_id="F4-A001",
    )
    assert claim is None


def test_explicit_model_abstention_is_disclosed_without_forcing_medium_dimension_claim() -> None:
    plan = materialize_plan(
        PlannerDraft(
            dimensions=[
                _dimension("Core evidence", "core"),
                {**_dimension("Optional official commentary", "commentary"), "importance": "medium"},
            ],
        ),
        spec=ResearchRunSpec(
            question="Investigate market developments.", minimum_dimensions=2
        ),
        planner_provider="test",
        planner_model="test-model",
    )
    optional = plan.dimensions[1]
    gap = _generation_failure_gap(
        dimension=optional,
        validation_feedback="claims list was empty",
        last_normalized={
            "claims": [],
            "generation_notes": ["No direct official statement in supplied evidence."],
            "omitted_uncertain_topics": ["Direct competitor commentary"],
        },
        explicit_evidence_abstention=True,
    )
    assert gap["kind"] == "claim_generation_abstained_no_supported_claim"
    assert gap["blocking"] is False
    assert "No direct official statement" in gap["reason"]


def test_translation_review_corrects_then_requires_second_pass() -> None:
    parsed = parse_html_blocks(
        RAW_BODY, source_id=SOURCE_URL, artifact_id=RAW_ARTIFACT_ID
    )[0].model_dump(mode="json")
    parsed["source_url"] = SOURCE_URL
    candidate = GeneratedClaim.model_validate(
        {
            "external_id": "F4-A001",
            "statement": "错误的目标语言陈述。",
            "source_language_statement": parsed["text"],
            "claim_type": "policy",
            "subject": "Example Service policy",
            "qualifiers": [],
            "materiality": "material",
            "model_confidence": 0.8,
            "status": "proposed",
            "evidence": [
                {
                    "block_id": parsed["id"],
                    "exact_quote": parsed["text"],
                    "relation": "supports",
                }
            ],
        }
    )

    class TranslationProvider:
        name = "deepseek"
        model = "deepseek-v4-pro"
        thinking_enabled = True
        reasoning_effort = "high"

        def __init__(self) -> None:
            self.calls = 0

        def generate_json(self, **_: Any) -> StructuredModelResponse:
            self.calls += 1
            if self.calls == 1:
                content = {
                    "equivalent": False,
                    "issue_codes": ["terminology_mismatch"],
                    "review_summary": "The target meaning differs.",
                    "corrected_statement": "示例服务政策称，客户数据仅用于提供所请求的服务。",
                }
            elif self.calls == 2:
                content = {
                    "equivalent": False,
                    "issue_codes": ["scope_mismatch"],
                    "review_summary": "The condition still needs narrower scope.",
                    "corrected_statement": "示例服务政策说明，客户数据仅用于提供用户请求的服务。",
                }
            else:
                content = {
                    "equivalent": True,
                    "issue_codes": [],
                    "review_summary": "The corrected target is equivalent.",
                    "corrected_statement": None,
                }
            return StructuredModelResponse(
                content=content,
                model=self.model,
                request_id=f"translation-{self.calls}",
                latency_ms=1.0,
                input_tokens=10,
                prompt_cache_hit_tokens=0,
                prompt_cache_miss_tokens=10,
                output_tokens=10,
                total_tokens=20,
                finish_reason="stop",
            )

    provider = TranslationProvider()
    revised, audit = _translation_review(
        candidate=candidate,
        dimension_id="D01",
        blocks_by_id={str(parsed["id"]): parsed},
        task_id=uuid4(),
        spec=ResearchRunSpec(
            question="What policy boundary is documented?",
            minimum_dimensions=2,
            maximum_dimensions=2,
            maximum_queries=8,
        ),
        store=MemoryStore([parsed]),
        provider=provider,
        policy_decision={"allowed": True},
    )

    assert revised is not None
    assert revised.statement == "示例服务政策说明，客户数据仅用于提供用户请求的服务。"
    assert provider.calls == 3
    assert audit["status"] == "passed"
    assert len(audit["attempts"]) == 3


def test_report_closure_requires_replay_quality_and_counter_review() -> None:
    parsed = parse_html_blocks(
        RAW_BODY, source_id=SOURCE_URL, artifact_id=RAW_ARTIFACT_ID
    )[0].model_dump(mode="json")
    store = MemoryStore([parsed])
    spec = ResearchRunSpec(
        question="What policy boundary does Example Service document?",
        as_of=date(2026, 7, 21),
        minimum_dimensions=2,
        maximum_dimensions=2,
        maximum_queries=8,
        maximum_fetches=2,
        subject_domains=["example.com"],
    ).model_copy(update={"report_progress_heartbeat_seconds": 0.01})
    draft = PlannerDraft.model_validate(
        {"dimensions": [_dimension("Data use", "data use"), _dimension("Scope", "scope")]}
    )
    plan = materialize_plan(
        draft, spec=spec, planner_provider="deepseek", planner_model="deepseek-v4-pro"
    )
    source = EvidenceSource(
        requested_url=SOURCE_URL,
        final_url=SOURCE_URL,
        registrable_domain="example.com",
        query_ids=[query.id for query in plan.queries],
        dimension_ids=["D01", "D02"],
        intents=list(QueryIntent),
        status="fetched",
        content_type="text/html",
        render_mode="http",
        raw_artifact_id=RAW_ARTIFACT_ID,
        parsed_blocks_artifact_id=PARSED_ARTIFACT_ID,
        replayable_block_count=1,
    )
    coverage = [
        DimensionCoverage(
            dimension_id=dimension.id,
            attempted_intents=list(QueryIntent),
            successful_query_intents=list(QueryIntent),
            discovered_candidate_count=1,
            replayable_source_count=1,
            replayable_block_count=1,
            distinct_domains=["example.com"],
            keyword_hits=dimension.keywords,
            gaps=[],
        )
        for dimension in plan.dimensions
    ]
    stop = StopDecision(
        outcome=StopOutcome.ACQUISITION_SUFFICIENT,
        round_number=1,
        reasons=["test coverage complete"],
        total_replayable_sources=1,
    )

    provider = ClosureProvider(parsed)
    progress_events: list[dict[str, Any]] = []
    result = run_report_closure(
        spec=spec,
        plan=plan,
        evidence_sources=[source],
        coverage=coverage,
        stop_decision=stop,
        store=store,
        task_id=uuid4(),
        provider=provider,
        parent_artifact_id=uuid4(),
        progress_callback=lambda _phase, event: progress_events.append(event),
    )

    assert result.status == "draft_with_gaps"
    assert result.accepted_claim_count == 1
    assert result.rejected_claim_count == 1
    assert provider.max_active_calls >= 2
    assert [claim["claim_id"] for claim in result.final_report.answer] == [
        "F4-A001",
    ]
    progress_phases = {event["phase"] for event in progress_events}
    assert {
        "report_started",
        "model_call_started",
        "dimension_generation_completed",
        "claim_audit_completed",
        "report_completed",
        "report_heartbeat",
    } <= progress_phases
    assert result.final_report.publication_gate["passed"] is False
    assert any(
        gap["kind"] == "cross_dimension_duplicate"
        for gap in result.final_report.unresolved_gaps
    )
    assert result.final_report.publication_gate["requirements"]["all_published_quotes_exact"]
    assert result.final_report.publication_gate["requirements"][
        "all_published_claims_translation_reviewed"
    ]
    assert "final_research_report_json" in store.kinds
    assert "final_research_report_markdown" in store.kinds
    assert "research_claim_audit" in store.kinds
