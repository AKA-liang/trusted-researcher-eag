from __future__ import annotations

import json
import re
from datetime import date
from typing import Any
from uuid import UUID, uuid4

from trusted_researcher.acquisition.html_blocks import parse_html_blocks
from trusted_researcher.claim_automation.contracts import GeneratedClaim
from trusted_researcher.llm.base import ModelProviderError, StructuredModelResponse
from trusted_researcher.research_controller.contracts import (
    DimensionCoverage,
    EvidenceSource,
    QueryIntent,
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
    _claim_gap_records,
    _conflict_gap_records,
    _model_call,
    _quality_validation,
    _restore_truncated_quotes_for_known_blocks,
    _translation_review,
    run_report_closure,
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

    def generate_json(self, *, user_prompt: str, **_: Any) -> StructuredModelResponse:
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


def test_unresolved_semantic_conflict_blocks_verified_report_status() -> None:
    audit = ClaimAuditRecord(
        dimension_id="D01",
        original_candidate={"external_id": "F4-A001"},
        final_candidate={"external_id": "F4-A001"},
        grounding_validation={"failure_reasons": []},
        counter_review={
            "decision": "qualify",
            "unresolved_questions": ["The effective date still differs across primary sources."],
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
    )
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

    result = run_report_closure(
        spec=spec,
        plan=plan,
        evidence_sources=[source],
        coverage=coverage,
        stop_decision=stop,
        store=store,
        task_id=uuid4(),
        provider=ClosureProvider(parsed),
        parent_artifact_id=uuid4(),
    )

    assert result.status == "verified"
    assert result.accepted_claim_count == 2
    assert result.rejected_claim_count == 0
    assert result.final_report.publication_gate["passed"] is True
    assert result.final_report.publication_gate["requirements"]["all_published_quotes_exact"]
    assert result.final_report.publication_gate["requirements"][
        "all_published_claims_translation_reviewed"
    ]
    assert "final_research_report_json" in store.kinds
    assert "final_research_report_markdown" in store.kinds
    assert "research_claim_audit" in store.kinds
