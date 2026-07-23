"""Deterministic gates for model-proposed Claims."""

from __future__ import annotations

import re
from typing import Any
from uuid import UUID

from .contracts import ClaimType, GeneratedClaim
from ..acquisition.replay import replay_block


GATE_ALGORITHM_VERSION = "claim-gates-v0.2.0"


_TOKEN = re.compile(r"[a-z0-9]+", re.IGNORECASE)
_CJK_RUN = re.compile(r"[\u3400-\u9fff]+")
_NUMBER = re.compile(
    r"(?<![a-z0-9])\$?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?%?",
    re.IGNORECASE,
)
_STOP = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has", "have",
    "in", "is", "it", "of", "on", "or", "that", "the", "their", "this", "to", "under",
    "with", "states", "says",
}
_NEGATION = {
    "no", "not", "never", "without", "zero", "unless", "except",
    "不", "不会", "不能", "无", "没有", "未", "从不", "零", "除非", "例外",
}


def _tokens(value: str) -> set[str]:
    lowered = value.lower()
    tokens = {
        token for token in _TOKEN.findall(lowered) if token not in _STOP and len(token) > 1
    }
    for run in _CJK_RUN.findall(lowered):
        tokens.update(run)
        tokens.update(run[index : index + 2] for index in range(len(run) - 1))
    return tokens


def _numbers(value: str) -> set[str]:
    return {
        item.lower().lstrip("$").rstrip("%").replace(",", "")
        for item in _NUMBER.findall(value)
    }


def _morphologically_related(left: str, right: str) -> bool:
    """Match transparent English inflections without claiming semantic equivalence."""

    if left == right:
        return True
    if min(len(left), len(right)) < 5:
        return False
    return left[:5] == right[:5]


def validate_candidate(
    candidate: GeneratedClaim,
    blocks_by_id: dict[str, dict[str, Any]],
    raw_loader: Any,
) -> dict[str, Any]:
    checks: dict[str, bool] = {}
    reasons: list[str] = []
    resolved_blocks: list[dict[str, Any]] = []
    missing_ids = []
    quote_mismatches = []
    replay_failures = []
    raw_by_artifact: dict[UUID, bytes] = {}
    for reference in candidate.evidence:
        block = blocks_by_id.get(str(reference.block_id))
        if block is None:
            missing_ids.append(str(reference.block_id))
            continue
        if reference.exact_quote != block["text"]:
            quote_mismatches.append(str(reference.block_id))
            continue
        artifact_id = UUID(str(block["artifact_id"]))
        raw = raw_by_artifact.setdefault(artifact_id, raw_loader(artifact_id))
        replay = replay_block(raw, block)
        if not replay["matched"]:
            replay_failures.append({"block_id": str(reference.block_id), "reason": replay["reason"]})
            continue
        resolved_blocks.append(block)
    checks["all_block_ids_exist"] = not missing_ids
    checks["all_quotes_exact"] = not quote_mismatches
    checks["all_locators_replay"] = not replay_failures
    checks["citation_present"] = bool(candidate.evidence)
    checks["material_relation_present"] = candidate.materiality != "material" or any(
        reference.relation in {"supports", "qualifies", "refutes"}
        for reference in candidate.evidence
    )

    evidence_text = " ".join(block["text"] for block in resolved_blocks)
    statement_tokens = _tokens(candidate.source_language_statement)
    evidence_tokens = _tokens(evidence_text)
    overlap = statement_tokens & evidence_tokens
    lexical_ratio = len(overlap) / len(statement_tokens) if statement_tokens else 0.0
    checks["lexical_entailment_floor"] = lexical_ratio >= 0.3 and len(overlap) >= 2

    claim_numbers = _numbers(candidate.source_language_statement)
    if candidate.numeric_value:
        claim_numbers.update(_numbers(candidate.numeric_value))
    evidence_numbers = _numbers(evidence_text)
    checks["numeric_values_grounded"] = claim_numbers <= evidence_numbers
    if candidate.claim_type == ClaimType.QUANTITATIVE:
        checks["quantitative_fields_complete"] = all(
            [candidate.temporal_scope, candidate.numeric_value, candidate.unit, candidate.billing_basis]
        )
    else:
        checks["quantitative_fields_complete"] = True

    statement_negation = _tokens(candidate.source_language_statement) & _NEGATION
    evidence_negation = _tokens(evidence_text) & _NEGATION
    checks["negation_grounded"] = statement_negation <= evidence_negation
    qualifier_grounding: list[dict[str, Any]] = []
    for qualifier in candidate.qualifiers:
        qualifier_tokens = _tokens(qualifier)
        grounded_tokens = {
            token
            for token in qualifier_tokens
            if any(_morphologically_related(token, item) for item in evidence_tokens)
        }
        grounding_ratio = len(grounded_tokens) / len(qualifier_tokens) if qualifier_tokens else 0.0
        qualifier_negation = qualifier_tokens & _NEGATION
        qualifier_grounding.append(
            {
                "qualifier": qualifier,
                "grounded_tokens": sorted(grounded_tokens),
                "grounding_ratio": round(grounding_ratio, 6),
                "negation_grounded": qualifier_negation <= evidence_negation,
                "passed": grounding_ratio >= 0.5 and qualifier_negation <= evidence_negation,
            }
        )
    checks["qualifiers_grounded"] = all(item["passed"] for item in qualifier_grounding)
    checks["status_is_proposed"] = candidate.status == "proposed"
    subject_tokens = _tokens(candidate.subject)
    subject_context = _tokens(
        f"{candidate.statement} {candidate.source_language_statement} {evidence_text} "
        + " ".join(block.get("source_url", "") for block in resolved_blocks)
    )
    grounded_subject_tokens = {
        token
        for token in subject_tokens
        if any(_morphologically_related(token, context_token) for context_token in subject_context)
    }
    subject_grounding_ratio = (
        len(grounded_subject_tokens) / len(subject_tokens) if subject_tokens else 0.0
    )
    checks["subject_present"] = bool(subject_tokens) and subject_grounding_ratio >= 0.6

    for name, passed in checks.items():
        if not passed:
            reasons.append(name)
    hard_fail = not all(
        checks[name]
        for name in (
            "all_block_ids_exist",
            "all_quotes_exact",
            "all_locators_replay",
            "citation_present",
            "status_is_proposed",
        )
    )
    gate_status = "rejected" if hard_fail else "passed" if all(checks.values()) else "repair"
    return {
        "gate_status": gate_status,
        "checks": checks,
        "failure_reasons": reasons,
        "missing_block_ids": missing_ids,
        "quote_mismatch_block_ids": quote_mismatches,
        "replay_failures": replay_failures,
        "resolved_block_ids": [block["id"] for block in resolved_blocks],
        "lexical_overlap_tokens": sorted(overlap),
        "lexical_overlap_ratio": round(lexical_ratio, 6),
        "claim_numeric_tokens": sorted(claim_numbers),
        "evidence_numeric_tokens": sorted(evidence_numbers),
        "subject_grounded_tokens": sorted(grounded_subject_tokens),
        "subject_grounding_ratio": round(subject_grounding_ratio, 6),
        "qualifier_grounding": qualifier_grounding,
    }
