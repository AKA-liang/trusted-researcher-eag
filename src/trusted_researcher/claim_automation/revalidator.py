"""Offline deterministic revalidation of previously generated Claim candidates."""

from __future__ import annotations

import argparse
import json
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable
from uuid import UUID

from .contracts import GeneratedClaim
from .gates import GATE_ALGORITHM_VERSION, validate_candidate
from ..environment import load_env_file
from ..task_store import TaskStore


def candidate_from_record(record: dict[str, Any]) -> GeneratedClaim:
    """Reconstruct the strict candidate schema from an enriched result record."""

    candidate_value = {
        key: value
        for key, value in record.items()
        if key
        in {
            "external_id",
            "statement",
            "source_language_statement",
            "claim_type",
            "subject",
            "temporal_scope",
            "numeric_value",
            "unit",
            "billing_basis",
            "qualifiers",
            "materiality",
            "model_confidence",
            "status",
        }
    }
    candidate_value["evidence"] = [
        {
            "block_id": evidence["block_id"],
            "exact_quote": evidence["exact_quote"],
            "relation": evidence["relation"],
        }
        for evidence in record["evidence"]
    ]
    return GeneratedClaim.model_validate(candidate_value)


def revalidate_candidate_records(
    candidates: list[dict[str, Any]],
    blocks_by_id: dict[str, dict[str, Any]],
    raw_loader: Callable[[UUID], bytes],
) -> list[tuple[GeneratedClaim, dict[str, Any], dict[str, Any]]]:
    """Re-run deterministic gates without invoking or editing model content."""

    revalidated: list[tuple[GeneratedClaim, dict[str, Any], dict[str, Any]]] = []
    for record in candidates:
        candidate = candidate_from_record(record)
        validation = validate_candidate(candidate, blocks_by_id, raw_loader)
        updated = deepcopy(record)
        updated["validation"] = validation
        revalidated.append((candidate, validation, updated))
    return revalidated


def _blind_packet(result: dict[str, Any]) -> dict[str, Any]:
    passed = [
        item for item in result["candidates"] if item["validation"]["gate_status"] == "passed"
    ]
    return {
        "schema_version": "0.2.0",
        "task_id": result["task_id"],
        "generation_id": result["generation_id"],
        "gate_algorithm_version": GATE_ALGORITHM_VERSION,
        "instructions": (
            "Do not infer system confidence. For each candidate mark human_label as supported, "
            "overstated, missing_qualifier, or insufficient_evidence, and add notes."
        ),
        "items": [
            {
                "candidate_external_id": item["external_id"],
                "statement": item["statement"],
                "source_language_statement": item["source_language_statement"],
                "claim_type": item["claim_type"],
                "subject": item["subject"],
                "temporal_scope": item["temporal_scope"],
                "numeric_value": item["numeric_value"],
                "unit": item["unit"],
                "billing_basis": item["billing_basis"],
                "qualifiers": item["qualifiers"],
                "evidence": [
                    {
                        "source_url": evidence["source_url"],
                        "exact_quote": evidence["exact_quote"],
                        "relation": evidence["relation"],
                    }
                    for evidence in item["evidence"]
                ],
                "human_label": None,
                "human_notes": None,
            }
            for item in passed
        ],
    }


def revalidate_result(
    input_path: Path,
    *,
    output_path: Path,
    blind_review_path: Path,
) -> dict[str, Any]:
    load_env_file(Path(".env"))
    result = json.loads(input_path.read_text(encoding="utf-8"))
    task_id = UUID(result["task_id"])
    with TaskStore() as store:
        block_documents = store.load_json_artifacts(task_id, "parsed_blocks")
        blocks_by_id = {
            str(block["id"]): block for document in block_documents for block in document
        }
        rows = revalidate_candidate_records(
            result["candidates"],
            blocks_by_id,
            lambda artifact_id: store.load_artifact_bytes(task_id, artifact_id),
        )
        updated_records = []
        for candidate, validation, record in rows:
            (
                _,
                revision_id,
                revision_no,
                validation_run_id,
                became_current,
            ) = store.persist_claim_candidate_version(
                task_id=task_id,
                model_run_id=UUID(record["model_run_id"]),
                candidate=candidate,
                gate_status=validation["gate_status"],
                validation=validation,
                gate_algorithm_version=GATE_ALGORITHM_VERSION,
                source_kind="model_output",
                actor_id="governed-claim-generator",
                change_reason="Original model-proposed candidate revalidated offline",
            )
            record["revision"] = {
                "revision_id": str(revision_id),
                "revision_no": revision_no,
                "validation_run_id": str(validation_run_id),
                "became_current_projection": became_current,
            }
            updated_records.append(record)
        result["candidates"] = updated_records
        result["gate_algorithm_version"] = GATE_ALGORITHM_VERSION
        result["gate_passed_count"] = sum(
            validation["gate_status"] == "passed" for _, validation, _ in rows
        )
        result["repair_count"] = sum(
            validation["gate_status"] == "repair" for _, validation, _ in rows
        )
        result["rejected_count"] = sum(
            validation["gate_status"] == "rejected" for _, validation, _ in rows
        )
        result["passed"] = bool(result["gate_passed_count"]) and result[
            "all_candidates_remain_proposed"
        ]
        blind_packet = _blind_packet(result)
        result["blind_review_item_count"] = len(blind_packet["items"])
        artifact_id, _, digest = store.save_json(
            task_id=task_id,
            artifact_kind="claim_automation_revalidation_result",
            filename="claim-automation-revalidation-result.json",
            value=result,
            sensitivity=store.get_task_context(task_id)["sensitivity"],
        )
        result["revalidation_artifact_id"] = str(artifact_id)
        result["revalidation_sha256"] = digest
        store.append_event(
            task_id,
            "claim_automation.revalidated",
            "deterministic-claim-gates",
            {
                "generation_id": result["generation_id"],
                "gate_algorithm_version": GATE_ALGORITHM_VERSION,
                "gate_passed": result["gate_passed_count"],
                "repair": result["repair_count"],
                "rejected": result["rejected_count"],
                "artifact_id": str(artifact_id),
            },
        )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    blind_review_path.parent.mkdir(parents=True, exist_ok=True)
    blind_review_path.write_text(
        json.dumps(blind_packet, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Re-run deterministic Claim gates without a model")
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--blind-review", type=Path, required=True)
    args = parser.parse_args()
    result = revalidate_result(
        args.input,
        output_path=args.output,
        blind_review_path=args.blind_review,
    )
    print(
        json.dumps(
            {
                "gate_algorithm_version": result["gate_algorithm_version"],
                "gate_passed": result["gate_passed_count"],
                "repair": result["repair_count"],
                "rejected": result["rejected_count"],
            }
        )
    )
    return 0 if result["rejected_count"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
