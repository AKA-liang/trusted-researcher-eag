"""Apply an explicit, versioned Claim repair without mutating evidence or history."""

from __future__ import annotations

import argparse
import json
from copy import deepcopy
from pathlib import Path
from typing import Any
from uuid import UUID

from .contracts import ClaimRepairSpec, GeneratedClaim
from .gates import GATE_ALGORITHM_VERSION, validate_candidate
from .revalidator import _blind_packet, candidate_from_record
from ..environment import load_env_file
from ..task_store import TaskStore


def apply_repair_patch(candidate: GeneratedClaim, changes: dict[str, Any]) -> GeneratedClaim:
    """Apply only schema-approved content fields; evidence and status remain immutable."""

    original = candidate.model_dump(mode="json")
    revised = deepcopy(original)
    revised.update(changes)
    if revised["evidence"] != original["evidence"]:
        raise ValueError("repair cannot change evidence")
    if revised["external_id"] != original["external_id"] or revised["status"] != "proposed":
        raise ValueError("repair cannot change candidate identity or proposed status")
    return GeneratedClaim.model_validate(revised)


def _field_diff(before: GeneratedClaim, after: GeneratedClaim, fields: set[str]) -> dict[str, Any]:
    before_value = before.model_dump(mode="json")
    after_value = after.model_dump(mode="json")
    return {
        field: {"before": before_value.get(field), "after": after_value.get(field)}
        for field in sorted(fields)
        if before_value.get(field) != after_value.get(field)
    }


def _update_result_record(
    record: dict[str, Any],
    candidate: GeneratedClaim,
    validation: dict[str, Any],
    *,
    revision_id: UUID,
    revision_no: int,
    repair_attempt_id: UUID,
    repair_spec_id: str,
) -> dict[str, Any]:
    updated = deepcopy(record)
    for key, value in candidate.model_dump(mode="json", exclude={"evidence"}).items():
        updated[key] = value
    updated["validation"] = validation
    updated["revision"] = {
        "revision_id": str(revision_id),
        "revision_no": revision_no,
        "repair_attempt_id": str(repair_attempt_id),
        "repair_spec_id": repair_spec_id,
    }
    return updated


def run_claim_repair(
    spec_path: Path,
    generation_result_path: Path,
    *,
    output_path: Path,
    blind_review_path: Path,
) -> dict[str, Any]:
    load_env_file(Path(".env"))
    spec = ClaimRepairSpec.model_validate_json(spec_path.read_text(encoding="utf-8"))
    generation = json.loads(generation_result_path.read_text(encoding="utf-8"))
    if generation["task_id"] != str(spec.task_id):
        raise ValueError("repair spec and generation result belong to different tasks")
    if generation["generation_id"] != spec.generation_id:
        raise ValueError("repair spec references a different generation")
    target_record = next(
        (
            item
            for item in generation["candidates"]
            if item["external_id"] == spec.candidate_external_id
        ),
        None,
    )
    if target_record is None:
        raise KeyError(f"candidate not found in generation: {spec.candidate_external_id}")
    original = candidate_from_record(target_record)
    revised = apply_repair_patch(original, spec.proposed_changes)
    diff = _field_diff(original, revised, set(spec.proposed_changes))
    if not diff:
        raise ValueError("repair spec does not change candidate content")

    with TaskStore() as store:
        context = store.get_task_context(spec.task_id)
        blocks = store.load_json_artifacts(spec.task_id, "parsed_blocks")
        blocks_by_id = {str(block["id"]): block for document in blocks for block in document}
        raw_loader = lambda artifact_id: store.load_artifact_bytes(spec.task_id, artifact_id)
        validation_before = validate_candidate(original, blocks_by_id, raw_loader)
        if not set(spec.expected_failure_reasons) <= set(validation_before["failure_reasons"]):
            raise ValueError("candidate no longer has the expected repair reasons")
        candidate_id = store.get_claim_candidate_id(
            task_id=spec.task_id, external_id=spec.candidate_external_id
        )
        original_revision_id, original_revision_no, _, original_sha256 = (
            store.append_claim_candidate_revision(
                task_id=spec.task_id,
                candidate_id=candidate_id,
                parent_revision_id=None,
                source_kind="model_output",
                actor_id="governed-claim-generator",
                model_run_id=UUID(target_record["model_run_id"]),
                candidate_payload=original.model_dump(mode="json"),
                change_reason="Original model-proposed candidate",
            )
        )
        if original_revision_no != spec.expected_from_revision_no:
            raise ValueError(
                f"repair expected revision {spec.expected_from_revision_no}, "
                f"found {original_revision_no}"
            )
        validation_before_id = store.record_claim_candidate_validation(
            task_id=spec.task_id,
            candidate_id=candidate_id,
            revision_id=original_revision_id,
            gate_algorithm_version=GATE_ALGORITHM_VERSION,
            gate_status=validation_before["gate_status"],
            validation=validation_before,
            actor_id="deterministic-claim-gates",
        )
        repair_spec_artifact_id, _, repair_spec_sha256 = store.save_json(
            task_id=spec.task_id,
            artifact_kind="claim_repair_spec",
            filename=f"{spec.id}.json",
            value=spec.model_dump(mode="json"),
            sensitivity=context["sensitivity"],
        )
        validation_after = validate_candidate(revised, blocks_by_id, raw_loader)
        revised_revision_id, revised_revision_no, _, revised_sha256 = (
            store.append_claim_candidate_revision(
                task_id=spec.task_id,
                candidate_id=candidate_id,
                parent_revision_id=original_revision_id,
                source_kind=spec.method,
                actor_id=spec.actor_id,
                model_run_id=None,
                candidate_payload=revised.model_dump(mode="json"),
                change_reason=spec.rationale,
            )
        )
        validation_after_id = store.record_claim_candidate_validation(
            task_id=spec.task_id,
            candidate_id=candidate_id,
            revision_id=revised_revision_id,
            gate_algorithm_version=GATE_ALGORITHM_VERSION,
            gate_status=validation_after["gate_status"],
            validation=validation_after,
            actor_id="deterministic-claim-gates",
        )
        attempt_status = "applied" if validation_after["gate_status"] == "passed" else "failed"
        repair_attempt_id = store.record_claim_repair_attempt(
            repair_spec_id=spec.id,
            task_id=spec.task_id,
            candidate_id=candidate_id,
            from_revision_id=original_revision_id,
            to_revision_id=revised_revision_id,
            actor_id=spec.actor_id,
            method=spec.method,
            status=attempt_status,
            failure_reasons_before=validation_before["failure_reasons"],
            proposed_changes=spec.proposed_changes,
            field_diff=diff,
            rationale=spec.rationale,
            result_gate_status=validation_after["gate_status"],
            validation_after=validation_after,
        )
        store.upsert_claim_candidate(
            task_id=spec.task_id,
            model_run_id=UUID(target_record["model_run_id"]),
            candidate=revised,
            gate_status=validation_after["gate_status"],
            validation=validation_after,
        )
        store.set_claim_candidate_current_revision(
            task_id=spec.task_id,
            candidate_id=candidate_id,
            revision_id=revised_revision_id,
        )
        result = deepcopy(generation)
        result["schema_version"] = "0.3.0"
        result["source_generation_result"] = str(generation_result_path)
        result["repair_spec_id"] = spec.id
        result["candidates"] = [
            _update_result_record(
                item,
                revised,
                validation_after,
                revision_id=revised_revision_id,
                revision_no=revised_revision_no,
                repair_attempt_id=repair_attempt_id,
                repair_spec_id=spec.id,
            )
            if item["external_id"] == spec.candidate_external_id
            else item
            for item in generation["candidates"]
        ]
        result["gate_passed_count"] = sum(
            item["validation"]["gate_status"] == "passed" for item in result["candidates"]
        )
        result["repair_count"] = sum(
            item["validation"]["gate_status"] == "repair" for item in result["candidates"]
        )
        result["rejected_count"] = sum(
            item["validation"]["gate_status"] == "rejected" for item in result["candidates"]
        )
        result["all_candidates_remain_proposed"] = all(
            item["status"] == "proposed" for item in result["candidates"]
        )
        result["repair_summary"] = {
            "candidate_external_id": spec.candidate_external_id,
            "repair_attempt_id": str(repair_attempt_id),
            "repair_spec_artifact_id": str(repair_spec_artifact_id),
            "repair_spec_sha256": repair_spec_sha256,
            "from_revision": {
                "revision_id": str(original_revision_id),
                "revision_no": original_revision_no,
                "content_sha256": original_sha256,
                "validation_run_id": str(validation_before_id),
                "gate_status": validation_before["gate_status"],
                "failure_reasons": validation_before["failure_reasons"],
            },
            "to_revision": {
                "revision_id": str(revised_revision_id),
                "revision_no": revised_revision_no,
                "content_sha256": revised_sha256,
                "validation_run_id": str(validation_after_id),
                "gate_status": validation_after["gate_status"],
                "failure_reasons": validation_after["failure_reasons"],
            },
            "field_diff": diff,
            "evidence_unchanged": (
                original.model_dump(mode="json")["evidence"]
                == revised.model_dump(mode="json")["evidence"]
            ),
            "status_remains_proposed": revised.status == "proposed",
            "revision_history": store.claim_candidate_revision_history(
                task_id=spec.task_id, candidate_id=candidate_id
            ),
        }
        blind_packet = _blind_packet(result)
        result["blind_review_item_count"] = len(blind_packet["items"])
        result["passed"] = (
            result["gate_passed_count"] > 0
            and result["rejected_count"] == 0
            and result["all_candidates_remain_proposed"]
        )
        result_artifact_id, _, result_sha256 = store.save_json(
            task_id=spec.task_id,
            artifact_kind="claim_automation_repair_result",
            filename=f"{spec.id}-result.json",
            value=result,
            sensitivity=context["sensitivity"],
        )
        result["repair_result_artifact_id"] = str(result_artifact_id)
        result["repair_result_sha256"] = result_sha256
        store.save_json(
            task_id=spec.task_id,
            artifact_kind="claim_candidate_post_repair_blind_review_packet",
            filename=f"{spec.id}-blind-review.json",
            value=blind_packet,
            sensitivity=context["sensitivity"],
        )
        store.append_event(
            spec.task_id,
            "claim_automation.repair_applied",
            spec.actor_id,
            {
                "repair_spec_id": spec.id,
                "candidate_external_id": spec.candidate_external_id,
                "repair_attempt_id": str(repair_attempt_id),
                "from_revision_id": str(original_revision_id),
                "to_revision_id": str(revised_revision_id),
                "result_gate_status": validation_after["gate_status"],
                "evidence_unchanged": result["repair_summary"]["evidence_unchanged"],
                "status": revised.status,
                "result_artifact_id": str(result_artifact_id),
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
    parser = argparse.ArgumentParser(description="Apply a versioned, evidence-immutable Claim repair")
    parser.add_argument("--spec", type=Path, required=True)
    parser.add_argument("--generation-result", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--blind-review", type=Path, required=True)
    args = parser.parse_args()
    result = run_claim_repair(
        args.spec,
        args.generation_result,
        output_path=args.output,
        blind_review_path=args.blind_review,
    )
    summary = result["repair_summary"]
    print(
        json.dumps(
            {
                "candidate": summary["candidate_external_id"],
                "from_revision": summary["from_revision"]["revision_no"],
                "to_revision": summary["to_revision"]["revision_no"],
                "gate_status": summary["to_revision"]["gate_status"],
                "evidence_unchanged": summary["evidence_unchanged"],
                "status_remains_proposed": summary["status_remains_proposed"],
            }
        )
    )
    return 0 if summary["to_revision"]["gate_status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
