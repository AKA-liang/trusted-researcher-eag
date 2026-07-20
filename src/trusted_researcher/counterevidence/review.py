"""Replay and persist an owner-authorized AI counterevidence review packet."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any
from uuid import UUID

from .contracts import (
    ClaimResearchTarget,
    CounterevidencePlan,
    CounterevidenceReviewPacket,
)
from ..acquisition.replay import replay_block
from ..environment import load_env_file
from ..task_store import TaskStore


def _block_index(documents: list[list[dict[str, Any]]]) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    duplicates: set[str] = set()
    for document in documents:
        for block in document:
            block_id = str(block["id"])
            if block_id in index:
                duplicates.add(block_id)
            index[block_id] = block
    if duplicates:
        raise ValueError(f"parsed block IDs are not unique in task: {sorted(duplicates)}")
    return index


def _validate_and_replay(
    store: TaskStore,
    task_id: UUID,
    packet: CounterevidenceReviewPacket,
    blocks: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    selected_ids = {
        str(reference.block_id)
        for decision in [*packet.decisions, *packet.new_claims]
        for reference in decision.evidence
    }
    missing = sorted(selected_ids - blocks.keys())
    if missing:
        raise ValueError(f"review references blocks absent from task: {missing}")
    replayed: dict[str, dict[str, Any]] = {}
    raw_by_artifact: dict[UUID, bytes] = {}
    for block_id in sorted(selected_ids):
        block = blocks[block_id]
        artifact_id = UUID(str(block["artifact_id"]))
        raw = raw_by_artifact.setdefault(
            artifact_id,
            store.load_artifact_bytes(task_id, artifact_id),
        )
        replay = replay_block(raw, block)
        if not replay["matched"]:
            raise ValueError(f"review evidence failed immutable replay: {block_id}")
        replayed[block_id] = replay
    return replayed


def apply_review_packet(
    plan_path: Path,
    review_path: Path,
    *,
    output_path: Path | None = None,
) -> dict[str, Any]:
    load_env_file(Path(".env"))
    plan = CounterevidencePlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
    packet = CounterevidenceReviewPacket.model_validate_json(review_path.read_text(encoding="utf-8"))
    if packet.task_id != plan.task_id or packet.plan_id != plan.id:
        raise ValueError("review packet does not belong to the plan task")
    plan_target_ids = {target.claim_external_id for target in plan.targets}
    decision_ids = {decision.claim_external_id for decision in packet.decisions}
    if decision_ids != plan_target_ids:
        raise ValueError(
            "review packet must decide every planned claim exactly once; "
            f"missing={sorted(plan_target_ids - decision_ids)}, extra={sorted(decision_ids - plan_target_ids)}"
        )

    with TaskStore() as store:
        blocks = _block_index(store.load_json_artifacts(plan.task_id, "parsed_blocks"))
        replayed = _validate_and_replay(store, plan.task_id, packet, blocks)
        with store.database.cursor() as cursor:
            rows = cursor.execute(
                "SELECT external_id, statement FROM claim WHERE task_id = %s",
                (plan.task_id,),
            ).fetchall()
        statements = {row[0]: row[1] for row in rows}
        missing_claims = sorted(plan_target_ids - statements.keys())
        if missing_claims:
            raise ValueError(f"planned claims are absent from task: {missing_claims}")

        decision_by_id = {decision.claim_external_id: decision for decision in packet.decisions}
        target_by_id = {target.claim_external_id: target for target in plan.targets}
        persisted_claims: list[dict[str, Any]] = []
        claim_uuid_by_external: dict[str, UUID] = {}

        for external_id in sorted(decision_by_id):
            decision = decision_by_id[external_id]
            claim_id = store.upsert_claim(
                task_id=plan.task_id,
                external_id=external_id,
                statement=statements[external_id],
                status=decision.status,
                confidence=decision.confidence,
                reasoning=decision.reasoning,
                qualifiers=decision.qualifiers,
            )
            claim_uuid_by_external[external_id] = claim_id
            evidence_rows = []
            for reference in decision.evidence:
                block = blocks[str(reference.block_id)]
                evidence_id = store.add_evidence_span(
                    task_id=plan.task_id,
                    artifact_id=UUID(str(block["artifact_id"])),
                    exact_quote=block["text"],
                    locator=block["locator"],
                )
                store.link_claim_evidence(claim_id, evidence_id, reference.relation)
                evidence_rows.append(
                    {
                        "evidence_span_id": str(evidence_id),
                        "block_id": str(reference.block_id),
                        "artifact_id": str(block["artifact_id"]),
                        "source_url": block["source_url"],
                        "exact_quote": block["text"],
                        "locator": block["locator"],
                        "relation": reference.relation,
                        "note": reference.note,
                        "replay_matched": replayed[str(reference.block_id)]["matched"],
                    }
                )
            updated_target = target_by_id[external_id].model_copy(
                update={
                    "verification_level": decision.verification_level,
                    "counterevidence_status": decision.counterevidence_status,
                }
            )
            store.upsert_claim_research_state(task_id=plan.task_id, target=updated_target)
            persisted_claims.append(
                {
                    "claim_id": str(claim_id),
                    "external_id": external_id,
                    "statement": statements[external_id],
                    **decision.model_dump(mode="json", exclude={"claim_external_id", "evidence"}),
                    "evidence": evidence_rows,
                }
            )

        for reviewed_claim in packet.new_claims:
            claim_id = store.upsert_claim(
                task_id=plan.task_id,
                external_id=reviewed_claim.claim_external_id,
                statement=reviewed_claim.statement,
                status=reviewed_claim.status,
                confidence=reviewed_claim.confidence,
                reasoning=reviewed_claim.reasoning,
                qualifiers=reviewed_claim.qualifiers,
            )
            claim_uuid_by_external[reviewed_claim.claim_external_id] = claim_id
            evidence_rows = []
            for reference in reviewed_claim.evidence:
                block = blocks[str(reference.block_id)]
                evidence_id = store.add_evidence_span(
                    task_id=plan.task_id,
                    artifact_id=UUID(str(block["artifact_id"])),
                    exact_quote=block["text"],
                    locator=block["locator"],
                )
                store.link_claim_evidence(claim_id, evidence_id, reference.relation)
                evidence_rows.append(
                    {
                        "evidence_span_id": str(evidence_id),
                        "block_id": str(reference.block_id),
                        "artifact_id": str(block["artifact_id"]),
                        "source_url": block["source_url"],
                        "exact_quote": block["text"],
                        "locator": block["locator"],
                        "relation": reference.relation,
                        "note": reference.note,
                        "replay_matched": replayed[str(reference.block_id)]["matched"],
                    }
                )
            new_target = ClaimResearchTarget(
                claim_external_id=reviewed_claim.claim_external_id,
                statement=reviewed_claim.statement,
                dimension=reviewed_claim.dimension,
                materiality=reviewed_claim.materiality,
                verification_level=reviewed_claim.verification_level,
                expected_source_types=["reviewed_primary_or_counter_source"],
                counterevidence_status=reviewed_claim.counterevidence_status,
            )
            store.upsert_claim_research_state(task_id=plan.task_id, target=new_target)
            persisted_claims.append(
                {
                    "claim_id": str(claim_id),
                    "external_id": reviewed_claim.claim_external_id,
                    **reviewed_claim.model_dump(
                        mode="json", exclude={"claim_external_id", "evidence"}
                    ),
                    "evidence": evidence_rows,
                }
            )

        conflict_rows = []
        for conflict in packet.conflicts:
            conflict_id = store.upsert_conflict(
                task_id=plan.task_id,
                topic=conflict.topic,
                status=conflict.status,
                resolution=conflict.resolution,
            )
            members = []
            for member in conflict.members:
                claim_id = claim_uuid_by_external[member.claim_external_id]
                store.upsert_conflict_member(
                    task_id=plan.task_id,
                    conflict_id=conflict_id,
                    claim_id=claim_id,
                    position=member.position,
                )
                members.append({"claim_external_id": member.claim_external_id, "position": member.position})
            conflict_rows.append(
                {
                    "conflict_id": str(conflict_id),
                    "topic": conflict.topic,
                    "status": conflict.status,
                    "resolution": conflict.resolution,
                    "members": members,
                }
            )

        gap_rows = []
        for gap in packet.gaps:
            gap_id = store.upsert_evidence_gap(task_id=plan.task_id, gap=gap)
            gap_rows.append({"gap_id": str(gap_id), **gap.model_dump(mode="json")})

        result = {
            "schema_version": "0.1.0",
            "task_id": str(plan.task_id),
            "plan_id": plan.id,
            "reviewer_type": packet.reviewer_type,
            "human_review_completed": packet.human_review_completed,
            "as_of": packet.as_of,
            "planned_claim_count": len(packet.decisions),
            "new_claim_count": len(packet.new_claims),
            "selected_evidence_count": len(replayed),
            "replay_passed_count": len(replayed),
            "claims": persisted_claims,
            "conflicts": conflict_rows,
            "gaps": gap_rows,
            "passed": True,
        }
        artifact_id, _, digest = store.save_json(
            task_id=plan.task_id,
            artifact_kind="counterevidence_review_result",
            filename="counterevidence-review-result.json",
            value=result,
            sensitivity="public",
        )
        result["artifact_id"] = str(artifact_id)
        result["sha256"] = digest
        store.append_event(
            plan.task_id,
            "counterevidence.review_completed",
            "ai-assisted-owner-authorized-reviewer",
            {
                "planned_claims": result["planned_claim_count"],
                "new_claims": result["new_claim_count"],
                "selected_evidence": result["selected_evidence_count"],
                "conflicts": len(conflict_rows),
                "gaps": len(gap_rows),
                "human_review_completed": False,
                "artifact_id": str(artifact_id),
            },
        )
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Apply a replay-verified counterevidence review packet")
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--review", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = apply_review_packet(args.plan, args.review, output_path=args.output)
    print(
        json.dumps(
            {
                "task_id": result["task_id"],
                "planned_claims": result["planned_claim_count"],
                "new_claims": result["new_claim_count"],
                "evidence": result["selected_evidence_count"],
                "conflicts": len(result["conflicts"]),
                "gaps": len(result["gaps"]),
                "passed": result["passed"],
            },
            ensure_ascii=False,
        )
    )
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
