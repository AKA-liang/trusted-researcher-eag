"""Resolve reviewed block IDs into persisted EvidenceSpan and Claim records."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from .environment import load_env_file
from .task_store import TaskStore


class ReviewedEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    block_id: UUID
    relation: str = Field(pattern="^(supports|refutes|qualifies|context)$")


class ReviewedClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    statement: str
    status: str = Field(pattern="^(proposed|verified|qualified|disputed|rejected|unknown)$")
    confidence: float = Field(ge=0, le=1)
    reasoning: str
    qualifiers: list[str] = Field(default_factory=list)
    evidence: list[ReviewedEvidence] = Field(default_factory=list)


class ReviewSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: UUID
    reviewed_at: str
    claims: list[ReviewedClaim]
    overall_unknowns: list[str]


def resolve_review(path: Path) -> dict[str, Any]:
    load_env_file(Path(".env"))
    review = ReviewSpec.model_validate_json(path.read_text(encoding="utf-8"))
    with TaskStore() as store:
        block_documents = store.load_json_artifacts(review.task_id, "parsed_blocks")
        block_by_id = {
            UUID(block["id"]): block
            for document in block_documents
            for block in document
        }
        resolved_claims: list[dict[str, Any]] = []
        for reviewed_claim in review.claims:
            claim_id = store.add_claim(
                task_id=review.task_id,
                external_id=reviewed_claim.id,
                statement=reviewed_claim.statement,
                status=reviewed_claim.status,
                confidence=reviewed_claim.confidence,
                reasoning=reviewed_claim.reasoning,
                qualifiers=reviewed_claim.qualifiers,
            )
            resolved_evidence = []
            for reference in reviewed_claim.evidence:
                if reference.block_id not in block_by_id:
                    raise ValueError(f"review references missing block: {reference.block_id}")
                block = block_by_id[reference.block_id]
                evidence_id = store.add_evidence_span(
                    task_id=review.task_id,
                    artifact_id=UUID(block["artifact_id"]),
                    exact_quote=block["text"],
                    locator=block["locator"],
                )
                store.link_claim_evidence(claim_id, evidence_id, reference.relation)
                resolved_evidence.append(
                    {
                        "evidence_span_id": str(evidence_id),
                        "block_id": str(reference.block_id),
                        "relation": reference.relation,
                        "source_url": block["source_url"],
                        "exact_quote": block["text"],
                        "locator": block["locator"],
                    }
                )
            resolved_claims.append(
                {
                    **reviewed_claim.model_dump(mode="json", exclude={"evidence"}),
                    "claim_id": str(claim_id),
                    "evidence": resolved_evidence,
                }
            )
        result = {
            "task_id": str(review.task_id),
            "reviewed_at": review.reviewed_at,
            "claims": resolved_claims,
            "overall_unknowns": review.overall_unknowns,
        }
        store.save_json(
            task_id=review.task_id,
            artifact_kind="reviewed_claims",
            filename="reviewed-claims.json",
            value=result,
            sensitivity="public",
        )
        store.append_event(
            review.task_id,
            "claims.reviewed",
            "local-reviewer",
            {"claim_count": len(resolved_claims)},
        )
        return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--review", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = resolve_review(args.review)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"task_id": result["task_id"], "claim_count": len(result["claims"])}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
