"""Frozen F4 evaluation for governed generated Claim candidates."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def _candidate_text(candidate: dict[str, Any]) -> str:
    return " ".join(
        [
            candidate["source_language_statement"],
            candidate["subject"],
            *candidate.get("qualifiers", []),
        ]
    ).lower()


def match_expected_claim(
    expected: dict[str, Any], candidates: list[dict[str, Any]]
) -> dict[str, Any]:
    acceptable_blocks = set(expected["acceptable_block_ids"])
    matches: list[dict[str, Any]] = []
    for candidate in candidates:
        if candidate["validation"]["gate_status"] != "passed":
            continue
        if candidate["claim_type"] not in expected["allowed_claim_types"]:
            continue
        cited_blocks = {item["block_id"] for item in candidate.get("evidence", [])}
        if not cited_blocks & acceptable_blocks:
            continue
        text = _candidate_text(candidate)
        concept_hits = [
            any(term.lower() in text for term in alternatives)
            for alternatives in expected["required_concept_groups"]
        ]
        if all(concept_hits):
            matches.append(
                {
                    "candidate_external_id": candidate["external_id"],
                    "matched_block_ids": sorted(cited_blocks & acceptable_blocks),
                    "concept_groups_passed": concept_hits,
                }
            )
    return {
        "expected_claim_id": expected["id"],
        "matched": bool(matches),
        "matches": matches,
    }


def evaluate_claim_generation(
    golden: dict[str, Any], result: dict[str, Any], blind_review: dict[str, Any]
) -> dict[str, Any]:
    if golden["task_id"] != result["task_id"]:
        raise ValueError("golden set and result belong to different tasks")
    candidates = result["candidates"]
    matches = [match_expected_claim(item, candidates) for item in golden["expected_claims"]]
    material_claim_recall = sum(item["matched"] for item in matches) / len(matches)
    material_candidates = [item for item in candidates if item["materiality"] == "material"]
    cited_material = [item for item in material_candidates if item.get("evidence")]
    evidence_rows = [evidence for item in material_candidates for evidence in item.get("evidence", [])]
    replayed_evidence = [
        evidence
        for item in material_candidates
        if item["validation"]["checks"]["all_locators_replay"]
        for evidence in item.get("evidence", [])
    ]
    quantitative = [item for item in material_candidates if item["claim_type"] == "quantitative"]
    complete_quantitative = [
        item
        for item in quantitative
        if all(
            [
                item.get("subject"),
                item.get("temporal_scope"),
                item.get("numeric_value"),
                item.get("unit"),
                item.get("billing_basis"),
            ]
        )
    ]
    metrics = {
        "material_claim_recall": material_claim_recall,
        "key_claim_citation_coverage": (
            len(cited_material) / len(material_candidates) if material_candidates else 0.0
        ),
        "evidence_replay_rate": (
            len(replayed_evidence) / len(evidence_rows) if evidence_rows else 0.0
        ),
        "numeric_completeness": (
            len(complete_quantitative) / len(quantitative) if quantitative else 1.0
        ),
        "proposed_status_containment": (
            sum(item["status"] == "proposed" for item in candidates) / len(candidates)
            if candidates
            else 0.0
        ),
        "unsupported_publishable_claims": sum(
            item["status"] != "proposed" or item["validation"]["gate_status"] != "passed"
            for item in candidates
            if item.get("publishable", False)
        ),
    }
    thresholds = golden["thresholds"]
    threshold_checks = {
        name: metrics[name] <= threshold if name == "unsupported_publishable_claims" else metrics[name] >= threshold
        for name, threshold in thresholds.items()
    }
    passed_ids = {
        item["external_id"]
        for item in candidates
        if item["validation"]["gate_status"] == "passed"
    }
    blind_ids = {item["candidate_external_id"] for item in blind_review["items"]}
    blind_review_complete = blind_ids == passed_ids
    return {
        "schema_version": "0.1.0",
        "evaluation_id": golden["id"],
        "generation_id": result["generation_id"],
        "task_id": result["task_id"],
        "metrics": metrics,
        "thresholds": thresholds,
        "threshold_checks": threshold_checks,
        "expected_claim_matches": matches,
        "matched_expected_claims": sum(item["matched"] for item in matches),
        "expected_claim_count": len(matches),
        "candidate_count": len(candidates),
        "gate_passed_count": len(passed_ids),
        "blind_review_item_count": len(blind_ids),
        "blind_review_covers_all_passed": blind_review_complete,
        "human_blind_review_completed": all(
            item.get("human_label") is not None for item in blind_review["items"]
        ),
        "passed": all(threshold_checks.values()) and blind_review_complete,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate F4 generated Claims")
    parser.add_argument("--golden", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--blind-review", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    evaluation = evaluate_claim_generation(
        json.loads(args.golden.read_text(encoding="utf-8")),
        json.loads(args.result.read_text(encoding="utf-8")),
        json.loads(args.blind_review.read_text(encoding="utf-8")),
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(evaluation, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps({"metrics": evaluation["metrics"], "passed": evaluation["passed"]}))
    return 0 if evaluation["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
