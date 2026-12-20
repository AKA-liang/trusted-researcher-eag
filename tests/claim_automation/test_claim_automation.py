from uuid import UUID

import pytest
from pydantic import ValidationError

from trusted_researcher.acquisition.html_blocks import parse_html_blocks
from trusted_researcher.claim_automation.contracts import (
    ClaimGenerationSpec,
    ClaimRepairSpec,
    GeneratedClaim,
)
from trusted_researcher.claim_automation.evaluator import match_expected_claim
from trusted_researcher.claim_automation.gates import _numbers, validate_candidate
from trusted_researcher.claim_automation.runner import normalize_model_payload
from trusted_researcher.claim_automation.repairer import apply_repair_patch
from trusted_researcher.llm.pricing import estimate_token_cost


ARTIFACT_ID = UUID("00000000-0000-0000-0000-000000000011")
URL = "https://cursor.example/pricing"
BODY = (
    b"<main><p>Cursor Teams Standard costs $32 per seat per month annually "
    b"and $40 per seat per month monthly.</p></main>"
)


def test_grouped_and_ungrouped_numeric_values_are_equivalent() -> None:
    assert _numbers("The price was 2,186,000 won.") == {"2186000"}
    assert _numbers("2186000") <= _numbers("The price was 2,186,000 won.")


def test_translated_subject_can_be_grounded_by_target_language_statement() -> None:
    raw = "<main><p>SK하이닉스 주식 가격 변동 공시</p></main>".encode()
    block = parse_html_blocks(
        raw,
        source_id="https://exchange.example/notice",
        artifact_id=ARTIFACT_ID,
    )[0].model_dump(mode="json")
    block["source_url"] = "https://exchange.example/notice"
    candidate = GeneratedClaim.model_validate(
        {
            "external_id": "F4-A009",
            "statement": "SK海力士发布了股票价格波动公告。",
            "source_language_statement": block["text"],
            "claim_type": "capability",
            "subject": "SK海力士",
            "qualifiers": [],
            "materiality": "material",
            "model_confidence": 0.8,
            "status": "proposed",
            "evidence": [
                {
                    "block_id": str(block["id"]),
                    "exact_quote": block["text"],
                    "relation": "supports",
                }
            ],
        }
    )
    result = validate_candidate(
        candidate, {str(block["id"]): block}, lambda _: raw
    )
    assert result["checks"]["subject_present"] is True


def _block() -> dict:
    parsed = parse_html_blocks(BODY, source_id=URL, artifact_id=ARTIFACT_ID)[0]
    return {**parsed.model_dump(mode="json"), "source_url": URL}


def _payload() -> dict:
    block = _block()
    return {
        "external_id": "F4-A001",
        "statement": "Cursor Teams Standard 年付每席位每月 32 美元，月付每席位每月 40 美元。",
        "source_language_statement": (
            "Cursor Teams Standard costs $32 per seat per month annually and $40 per seat per month monthly."
        ),
        "claim_type": "quantitative",
        "subject": "Cursor Teams Standard",
        "temporal_scope": "current pricing page",
        "numeric_value": "$32 annually and $40 monthly",
        "unit": "USD per seat per month",
        "billing_basis": "annual billing versus monthly billing",
        "qualifiers": ["annual plans"],
        "materiality": "material",
        "model_confidence": 0.9,
        "status": "proposed",
        "evidence": [
            {"block_id": block["id"], "exact_quote": block["text"], "relation": "supports"}
        ],
    }


def test_quantitative_claim_requires_complete_fields() -> None:
    payload = _payload()
    payload["unit"] = None
    with pytest.raises(ValidationError, match="quantitative claim missing fields"):
        GeneratedClaim.model_validate(payload)


def test_model_cannot_mark_candidate_verified() -> None:
    payload = _payload()
    payload["status"] = "verified"
    with pytest.raises(ValidationError):
        GeneratedClaim.model_validate(payload)


def test_candidate_gate_replays_quote_and_numbers() -> None:
    block = _block()
    candidate = GeneratedClaim.model_validate(_payload())
    result = validate_candidate(
        candidate,
        {str(block["id"]): block},
        lambda artifact_id: BODY,
    )
    assert result["gate_status"] == "passed"
    assert all(result["checks"].values())


def test_candidate_gate_rejects_quote_not_equal_to_block() -> None:
    block = _block()
    payload = _payload()
    payload["evidence"][0]["exact_quote"] = "Cursor Teams Standard costs $40."
    candidate = GeneratedClaim.model_validate(payload)
    result = validate_candidate(candidate, {str(block["id"]): block}, lambda artifact_id: BODY)
    assert result["gate_status"] == "rejected"
    assert not result["checks"]["all_quotes_exact"]


def test_subject_gate_accepts_inflection_but_rejects_unrelated_label() -> None:
    block = _block()
    payload = _payload()
    payload["subject"] = "Standard seat pricing"
    candidate = GeneratedClaim.model_validate(payload)
    result = validate_candidate(candidate, {str(block["id"]): block}, lambda artifact_id: BODY)
    assert result["checks"]["subject_present"]
    assert result["subject_grounding_ratio"] >= 0.6

    payload["subject"] = "unrelated fabricated topic"
    candidate = GeneratedClaim.model_validate(payload)
    result = validate_candidate(candidate, {str(block["id"]): block}, lambda artifact_id: BODY)
    assert not result["checks"]["subject_present"]

    payload["subject"] = "Cursor"
    candidate = GeneratedClaim.model_validate(payload)
    result = validate_candidate(candidate, {str(block["id"]): block}, lambda artifact_id: BODY)
    assert result["checks"]["subject_present"]


def test_gate_rejects_unsupported_exception_words_in_statement_and_qualifier() -> None:
    block = _block()
    payload = _payload()
    payload["source_language_statement"] += " unless a waiver overrides the plan."
    payload["qualifiers"] = ["without annual billing"]
    candidate = GeneratedClaim.model_validate(payload)
    result = validate_candidate(candidate, {str(block["id"]): block}, lambda artifact_id: BODY)
    assert result["gate_status"] == "repair"
    assert not result["checks"]["negation_grounded"]
    assert not result["checks"]["qualifiers_grounded"]


def test_chinese_source_statement_subject_and_qualifier_are_grounded() -> None:
    body = "如果您启用隐私模式，将启用零数据保留，我们不会存储或训练您的代码。".encode()
    raw = b"<meta charset='utf-8'><main><p>" + body + b"</p></main>"
    block = parse_html_blocks(
        raw,
        source_id="https://cursor.example/privacy",
        artifact_id=ARTIFACT_ID,
    )[0].model_dump(mode="json")
    block["source_url"] = "https://cursor.example/privacy"
    candidate = GeneratedClaim.model_validate(
        {
            "external_id": "F4-A001",
            "statement": "启用隐私模式后，代码不会被存储或用于训练。",
            "source_language_statement": block["text"],
            "claim_type": "policy",
            "subject": "隐私模式",
            "qualifiers": ["仅在启用隐私模式时有效"],
            "materiality": "material",
            "model_confidence": 0.9,
            "status": "proposed",
            "evidence": [
                {"block_id": block["id"], "exact_quote": block["text"], "relation": "supports"}
            ],
        }
    )
    result = validate_candidate(
        candidate, {str(block["id"]): block}, lambda _: raw
    )
    assert result["checks"]["lexical_entailment_floor"]
    assert result["checks"]["subject_present"]
    assert result["checks"]["qualifiers_grounded"]
    assert result["checks"]["negation_grounded"]


def test_chinese_gate_still_rejects_unrelated_subject_and_unsupported_exception() -> None:
    body = "隐私模式会保护代码。".encode()
    raw = b"<meta charset='utf-8'><main><p>" + body + b"</p></main>"
    block = parse_html_blocks(
        raw, source_id="https://cursor.example/privacy", artifact_id=ARTIFACT_ID
    )[0].model_dump(mode="json")
    block["source_url"] = "https://cursor.example/privacy"
    candidate = GeneratedClaim.model_validate(
        {
            "external_id": "F4-A001",
            "statement": "隐私模式会保护代码，除非管理员覆盖设置。",
            "source_language_statement": "隐私模式会保护代码，除非管理员覆盖设置。",
            "claim_type": "policy",
            "subject": "完全无关的财务审计",
            "qualifiers": ["除非管理员覆盖设置"],
            "materiality": "material",
            "model_confidence": 0.9,
            "status": "proposed",
            "evidence": [
                {"block_id": block["id"], "exact_quote": block["text"], "relation": "supports"}
            ],
        }
    )
    result = validate_candidate(candidate, {str(block["id"]): block}, lambda _: raw)
    assert not result["checks"]["subject_present"]
    assert not result["checks"]["negation_grounded"]
    assert not result["checks"]["qualifiers_grounded"]


def test_provider_alias_normalization_does_not_change_evidence_text() -> None:
    payload = {
        "claims": [
            {
                "qualifiers": "vendor stated",
                "materiality": "stated",
                "model_confidence": "high",
                "evidence": [{"exact_quote": "Exact immutable text.", "relation": "direct"}],
            }
        ],
        "generation_notes": "note",
        "omitted_uncertain_topics": [],
    }
    normalized, repairs = normalize_model_payload(payload)
    claim = normalized["claims"][0]
    assert claim["qualifiers"] == ["vendor stated"]
    assert claim["materiality"] == "material"
    assert claim["model_confidence"] == 0.9
    assert claim["evidence"][0]["relation"] == "supports"
    assert claim["evidence"][0]["exact_quote"] == "Exact immutable text."
    assert len(repairs) == 5


def test_temporal_scope_range_object_is_normalized_without_losing_boundaries() -> None:
    payload = {
        "claims": [
            {
                "temporal_scope": {"start": "2017-01-01", "end": "2017-12-31"},
                "evidence": [],
            }
        ],
        "generation_notes": [],
        "omitted_uncertain_topics": [],
    }
    normalized, repairs = normalize_model_payload(payload)
    assert normalized["claims"][0]["temporal_scope"] == "2017-01-01 to 2017-12-31"
    assert repairs == ["claims.0.temporal_scope:object_to_string"]


def test_evidence_relationship_alias_is_normalized_to_relation() -> None:
    payload = {
        "claims": [
            {
                "evidence": [
                    {
                        "block_id": "00000000-0000-0000-0000-000000000001",
                        "exact_quote": "Exact immutable text.",
                        "relationship": "support",
                    }
                ]
            }
        ],
        "generation_notes": [],
        "omitted_uncertain_topics": [],
    }
    normalized, repairs = normalize_model_payload(payload)
    evidence = normalized["claims"][0]["evidence"][0]
    assert evidence["relation"] == "supports"
    assert "relationship" not in evidence
    assert repairs == [
        "claims.0.evidence.0.relationship:alias_to_relation",
        "claims.0.evidence.0.relation:alias_normalized",
    ]


def test_counter_review_relation_and_status_aliases_preserve_proposed_contract() -> None:
    payload = {
        "claims": [
            {
                "status": "revised",
                "evidence": [
                    {
                        "exact_quote": "Exact counterevidence text.",
                        "relation": "contradicts",
                    }
                ],
            }
        ],
        "generation_notes": [],
        "omitted_uncertain_topics": [],
    }
    normalized, repairs = normalize_model_payload(payload)
    assert normalized["claims"][0]["status"] == "proposed"
    assert normalized["claims"][0]["evidence"][0]["relation"] == "refutes"
    assert repairs == [
        "claims.0.status:revised_to_proposed",
        "claims.0.evidence.0.relation:alias_normalized",
    ]


def test_prompt_source_url_metadata_is_removed_without_changing_quote() -> None:
    payload = {
        "claims": [
            {
                "evidence": [
                    {
                        "exact_quote": "Exact immutable text.",
                        "relation": "supports",
                        "source_url": "https://example.test/source",
                    }
                ]
            }
        ],
        "generation_notes": [],
        "omitted_uncertain_topics": [],
    }
    normalized, repairs = normalize_model_payload(payload)
    assert "source_url" not in normalized["claims"][0]["evidence"][0]
    assert normalized["claims"][0]["evidence"][0]["exact_quote"] == "Exact immutable text."
    assert repairs == ["claims.0.evidence.0.source_url:prompt_metadata_removed"]


def test_report_provider_aliases_preserve_evidence_text_and_record_materiality_mapping() -> None:
    payload = {
        "claims": [
            {
                "materiality": "medium",
                "evidence": [
                    {
                        "block_id": "00000000-0000-0000-0000-000000000001",
                        "text": "Complete immutable evidence block.",
                        "relation": "supports",
                    }
                ],
            }
        ],
        "generation_notes": [],
        "omitted_uncertain_topics": [],
    }
    normalized, repairs = normalize_model_payload(payload)
    claim = normalized["claims"][0]
    assert claim["materiality"] == "material"
    assert claim["evidence"][0]["exact_quote"] == "Complete immutable evidence block."
    assert "text" not in claim["evidence"][0]
    assert repairs == [
        "claims.0.materiality:medium_alias_to_material",
        "claims.0.evidence.0.text:alias_to_exact_quote",
    ]


def test_chinese_materiality_and_excerpt_aliases_are_audited_not_retried() -> None:
    payload = {
        "claims": [
            {
                "materiality": "高",
                "evidence": [
                    {
                        "block_id": "00000000-0000-0000-0000-000000000001",
                        "excerpt": "完整且不可变的证据块。",
                        "relation": "supports",
                    }
                ],
            }
        ],
        "generation_notes": [],
        "omitted_uncertain_topics": [],
    }
    normalized, repairs = normalize_model_payload(payload)
    assert normalized["claims"][0]["materiality"] == "material"
    assert normalized["claims"][0]["evidence"][0]["exact_quote"] == "完整且不可变的证据块。"
    assert "excerpt" not in normalized["claims"][0]["evidence"][0]
    assert repairs == [
        "claims.0.materiality:高_alias_to_material",
        "claims.0.evidence.0.excerpt:alias_to_exact_quote",
    ]


def test_block_text_alias_preserves_complete_quote_for_later_unique_reanchor() -> None:
    payload = {
        "claims": [
            {
                "evidence": [
                    {"block_text": "Complete block text.", "relation": "supports"}
                ]
            }
        ],
        "generation_notes": [],
        "omitted_uncertain_topics": [],
    }
    normalized, repairs = normalize_model_payload(payload)
    assert normalized["claims"][0]["evidence"][0] == {
        "exact_quote": "Complete block text.",
        "relation": "supports",
    }
    assert repairs == [
        "claims.0.evidence.0.block_text:alias_to_exact_quote"
    ]


def test_null_materiality_uses_explicit_contract_default_with_audit() -> None:
    payload = {
        "claims": [{"materiality": None, "evidence": []}],
        "generation_notes": [],
        "omitted_uncertain_topics": [],
    }
    normalized, repairs = normalize_model_payload(payload)
    assert "materiality" not in normalized["claims"][0]
    assert repairs == ["claims.0.materiality:null_to_default_material"]


def test_evidence_quote_string_becomes_reference_without_guessing_block_id() -> None:
    payload = {
        "claims": [{"evidence": "Complete immutable evidence block."}],
        "generation_notes": [],
        "omitted_uncertain_topics": [],
    }
    normalized, repairs = normalize_model_payload(payload)
    assert normalized["claims"][0]["evidence"] == [
        {"exact_quote": "Complete immutable evidence block.", "relation": "supports"}
    ]
    assert repairs == [
        "claims.0.evidence:single_value_to_list",
        "claims.0.evidence.0:quote_string_to_reference",
    ]


def test_null_qualifiers_use_empty_list_with_audit() -> None:
    payload = {
        "claims": [{"qualifiers": None, "evidence": []}],
        "generation_notes": [],
        "omitted_uncertain_topics": [],
    }
    normalized, repairs = normalize_model_payload(payload)
    assert normalized["claims"][0]["qualifiers"] == []
    assert repairs == ["claims.0.qualifiers:null_to_empty_list"]


def test_empty_object_qualifiers_use_empty_list_with_audit() -> None:
    payload = {
        "claims": [{"qualifiers": {}, "evidence": []}],
        "generation_notes": [],
        "omitted_uncertain_topics": [],
    }
    normalized, repairs = normalize_model_payload(payload)
    assert normalized["claims"][0]["qualifiers"] == []
    assert repairs == ["claims.0.qualifiers:empty_object_to_empty_list"]


def test_policy_materiality_evidence_id_and_notes_object_are_audited_aliases() -> None:
    payload = {
        "claims": [
            {
                "materiality": "policy",
                "evidence": [
                    {
                        "block_id": "00000000-0000-0000-0000-000000000001",
                        "external_id": "EV-001",
                        "exact_quote": "Full quote.",
                        "relation": "supports",
                    }
                ],
            }
        ],
        "generation_notes": {"summary": "Preserved note"},
        "omitted_uncertain_topics": [],
    }
    normalized, repairs = normalize_model_payload(payload)
    assert normalized["claims"][0]["materiality"] == "material"
    assert "external_id" not in normalized["claims"][0]["evidence"][0]
    assert normalized["generation_notes"] == ["summary: Preserved note"]
    assert repairs == [
        "claims.0.materiality:policy_alias_to_material",
        "claims.0.evidence.0.external_id:metadata_removed",
        "generation_notes:object_to_keyed_string_list",
    ]


def test_nested_confidence_and_intent_relations_are_explicitly_mapped() -> None:
    payload = {
        "claims": [
            {
                "model_confidence": {"level": "high"},
                "evidence": [
                    {"exact_quote": "History.", "relation": "change_history"},
                    {"exact_quote": "Boundary.", "relation": "limitation"},
                ],
            }
        ],
        "generation_notes": [],
        "omitted_uncertain_topics": [],
    }
    normalized, repairs = normalize_model_payload(payload)
    claim = normalized["claims"][0]
    assert claim["model_confidence"] == 0.9
    assert [item["relation"] for item in claim["evidence"]] == ["context", "qualifies"]
    assert repairs == [
        "claims.0.model_confidence.level:label_to_number",
        "claims.0.evidence.0.relation:alias_normalized",
        "claims.0.evidence.1.relation:alias_normalized",
    ]


def test_generation_batches_must_cover_topics_and_totals_exactly() -> None:
    value = {
        "schema_version": "0.1.0",
        "id": "test",
        "task_id": "44a08bf8-f512-4660-bc5c-76f2593612be",
        "as_of": "2026-07-20",
        "model": "deepseek-v4-pro",
        "minimum_claims": 2,
        "maximum_claims": 2,
        "required_topic_ids": ["price", "retention"],
        "pricing": {
            "currency": "CNY",
            "input_cache_hit_per_million": 0.025,
            "input_cache_miss_per_million": 3.0,
            "output_per_million": 6.0,
            "source_url": "https://example.test/pricing",
            "as_of": "2026-07-20",
        },
        "batches": [
            {
                "id": "price-only",
                "topic_ids": ["price"],
                "minimum_claims": 1,
                "maximum_claims": 1,
            },
            {
                "id": "retention-only",
                "topic_ids": ["retention"],
                "minimum_claims": 1,
                "maximum_claims": 1,
            },
        ],
    }
    assert len(ClaimGenerationSpec.model_validate(value).batches) == 2
    value["batches"][1]["topic_ids"] = ["price"]
    with pytest.raises(ValidationError, match="only one generation batch"):
        ClaimGenerationSpec.model_validate(value)


def test_golden_match_requires_gate_type_block_and_concepts() -> None:
    candidate = {
        "external_id": "F4-A001",
        "source_language_statement": "Standard costs $32 annually and $40 monthly per seat.",
        "subject": "Standard seat pricing",
        "qualifiers": [],
        "claim_type": "quantitative",
        "validation": {"gate_status": "passed"},
        "evidence": [{"block_id": "block-price"}],
    }
    expected = {
        "id": "C001",
        "allowed_claim_types": ["quantitative"],
        "acceptable_block_ids": ["block-price"],
        "required_concept_groups": [["standard"], ["32"], ["40"], ["seat"]],
    }
    assert match_expected_claim(expected, [candidate])["matched"]
    candidate["validation"]["gate_status"] = "repair"
    assert not match_expected_claim(expected, [candidate])["matched"]


def test_cost_estimate_uses_cache_breakdown_or_conservative_fallback() -> None:
    class Pricing:
        input_cache_hit_per_million = 0.025
        input_cache_miss_per_million = 3.0
        output_per_million = 6.0

    exact, basis = estimate_token_cost(
        Pricing(),
        input_tokens=1000,
        prompt_cache_hit_tokens=800,
        prompt_cache_miss_tokens=200,
        output_tokens=500,
    )
    assert exact == pytest.approx(0.00362)
    assert basis == "provider_cache_breakdown"
    upper, basis = estimate_token_cost(
        Pricing(),
        input_tokens=1000,
        prompt_cache_hit_tokens=None,
        prompt_cache_miss_tokens=None,
        output_tokens=500,
    )
    assert upper == pytest.approx(0.006)
    assert basis == "conservative_all_input_cache_miss"


def test_repair_spec_cannot_change_evidence_identity_or_status() -> None:
    value = {
        "id": "repair-1",
        "task_id": "44a08bf8-f512-4660-bc5c-76f2593612be",
        "generation_id": "generation-1",
        "candidate_external_id": "F4-A001",
        "expected_from_revision_no": 1,
        "expected_failure_reasons": ["negation_grounded"],
        "actor_id": "reviewer",
        "method": "human_edit",
        "rationale": "Remove unsupported wording",
        "evidence_immutable": True,
        "proposed_changes": {"evidence": []},
    }
    with pytest.raises(ValidationError, match="protected fields"):
        ClaimRepairSpec.model_validate(value)
    value["proposed_changes"] = {"status": "verified"}
    with pytest.raises(ValidationError, match="protected fields"):
        ClaimRepairSpec.model_validate(value)


def test_repair_patch_preserves_evidence_and_proposed_status() -> None:
    original = GeneratedClaim.model_validate(_payload())
    revised = apply_repair_patch(
        original,
        {
            "statement": "修订后的价格表述",
            "qualifiers": ["annual plans", "monthly plans"],
        },
    )
    assert revised.statement == "修订后的价格表述"
    assert revised.evidence == original.evidence
    assert revised.status == "proposed"


def test_descriptive_materiality_and_moderate_confidence_are_audited_aliases() -> None:
    payload = {
        "claims": [
            {
                "materiality": "key price level",
                "model_confidence": "moderate",
                "evidence": [],
            }
        ]
    }

    normalized, repairs = normalize_model_payload(payload)

    assert normalized["claims"][0]["materiality"] == "material"
    assert normalized["claims"][0]["model_confidence"] == 0.6
    assert "claims.0.materiality:descriptive_alias_to_material" in repairs
    assert "claims.0.model_confidence:label_to_number" in repairs
