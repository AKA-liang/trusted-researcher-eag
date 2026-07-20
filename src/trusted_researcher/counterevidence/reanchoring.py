"""Re-anchor reviewed claims to current task snapshots without fuzzy acceptance."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any
from uuid import UUID

from ..acquisition.replay import replay_block
from ..acquisition.urls import normalize_url
from ..environment import load_env_file
from ..task_store import TaskStore


def _normalized_quote(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _locator_shape(locator: dict[str, Any]) -> tuple[Any, ...]:
    if locator.get("kind") == "html_dom":
        return ("html_dom", locator.get("xpath"), locator.get("tag"))
    if locator.get("kind") == "text_offset":
        return ("text_offset", locator.get("text_start"), locator.get("text_end"))
    return (locator.get("kind"),)


def match_evidence_reference(
    reference: dict[str, Any],
    current_blocks: list[dict[str, Any]],
) -> dict[str, Any]:
    source_url = normalize_url(reference["source_url"])
    quote = _normalized_quote(reference["exact_quote"])
    candidates = [
        block
        for block in current_blocks
        if normalize_url(block["source_url"]) == source_url
        and _normalized_quote(block["text"]) == quote
    ]
    method = "unique_exact_quote_same_url"
    if len(candidates) > 1:
        old_shape = _locator_shape(reference.get("locator", {}))
        shaped = [block for block in candidates if _locator_shape(block["locator"]) == old_shape]
        if len(shaped) == 1:
            candidates = shaped
            method = "exact_quote_same_url_and_locator_shape"
    if len(candidates) != 1:
        return {
            "old_block_id": reference.get("block_id"),
            "source_url": reference["source_url"],
            "quote_sha256": hashlib.sha256(reference["exact_quote"].encode("utf-8")).hexdigest(),
            "status": "missing" if not candidates else "ambiguous",
            "candidate_count": len(candidates),
        }
    block = candidates[0]
    return {
        "old_block_id": reference.get("block_id"),
        "new_block_id": block["id"],
        "source_url": block["source_url"],
        "artifact_id": block["artifact_id"],
        "quote_sha256": hashlib.sha256(block["text"].encode("utf-8")).hexdigest(),
        "status": "matched",
        "method": method,
        "content_changed": reference["exact_quote"] != block["text"],
        "block": block,
    }


def build_reanchoring_report(
    baseline: dict[str, Any],
    current_blocks: list[dict[str, Any]],
    target_task_id: UUID,
) -> dict[str, Any]:
    unique_references: dict[str, dict[str, Any]] = {}
    relation_uses: dict[str, list[dict[str, str]]] = defaultdict(list)
    for claim in baseline["claims"]:
        for evidence in claim["evidence"]:
            old_id = evidence["block_id"]
            unique_references.setdefault(old_id, evidence)
            relation_uses[old_id].append({"claim_id": claim["id"], "relation": evidence["relation"]})
    mappings = []
    for old_id, reference in unique_references.items():
        match = match_evidence_reference(reference, current_blocks)
        match["relation_uses"] = relation_uses[old_id]
        mappings.append(match)
    matched = [item for item in mappings if item["status"] == "matched"]
    return {
        "schema_version": "0.1.0",
        "baseline_task_id": baseline.get("task_id"),
        "target_task_id": str(target_task_id),
        "claim_count": len(baseline["claims"]),
        "unique_evidence_reference_count": len(mappings),
        "matched_count": len(matched),
        "missing_count": sum(item["status"] == "missing" for item in mappings),
        "ambiguous_count": sum(item["status"] == "ambiguous" for item in mappings),
        "content_changed_count": sum(item.get("content_changed", False) for item in matched),
        "mappings": mappings,
        "passed": len(matched) == len(mappings) and bool(mappings),
    }


def reanchor_claims(
    baseline_path: Path,
    target_task_id: UUID,
    *,
    output_path: Path | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    load_env_file(Path(".env"))
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    with TaskStore() as store:
        documents = store.load_json_artifacts(target_task_id, "parsed_blocks")
        current_blocks = [block for document in documents for block in document]
        report = build_reanchoring_report(baseline, current_blocks, target_task_id)
        block_by_old_id = {
            item["old_block_id"]: item["block"]
            for item in report["mappings"]
            if item["status"] == "matched"
        }
        replay_failures = []
        raw_by_artifact: dict[UUID, bytes] = {}
        if report["passed"]:
            for block in block_by_old_id.values():
                artifact_id = UUID(str(block["artifact_id"]))
                raw = raw_by_artifact.setdefault(
                    artifact_id,
                    store.load_artifact_bytes(target_task_id, artifact_id),
                )
                replay = replay_block(raw, block)
                if not replay["matched"]:
                    replay_failures.append(replay)
        report["replay_total"] = len(block_by_old_id)
        report["replay_passed"] = len(block_by_old_id) - len(replay_failures)
        report["replay_failures"] = replay_failures
        report["passed"] = report["passed"] and not replay_failures

        resolved_claims = []
        if persist and report["passed"]:
            for baseline_claim in baseline["claims"]:
                claim_id = store.upsert_claim(
                    task_id=target_task_id,
                    external_id=baseline_claim["id"],
                    statement=baseline_claim["statement"],
                    status=baseline_claim["status"],
                    confidence=baseline_claim["confidence"],
                    reasoning=baseline_claim["reasoning"],
                    qualifiers=baseline_claim.get("qualifiers", []),
                )
                resolved_evidence = []
                for reference in baseline_claim["evidence"]:
                    block = block_by_old_id[reference["block_id"]]
                    evidence_span_id = store.add_evidence_span(
                        task_id=target_task_id,
                        artifact_id=UUID(str(block["artifact_id"])),
                        exact_quote=block["text"],
                        locator=block["locator"],
                    )
                    store.link_claim_evidence(claim_id, evidence_span_id, reference["relation"])
                    resolved_evidence.append(
                        {
                            "evidence_span_id": str(evidence_span_id),
                            "block_id": block["id"],
                            "relation": reference["relation"],
                            "source_url": block["source_url"],
                            "exact_quote": block["text"],
                            "locator": block["locator"],
                        }
                    )
                resolved_claims.append(
                    {
                        "claim_id": str(claim_id),
                        "external_id": baseline_claim["id"],
                        "statement": baseline_claim["statement"],
                        "status": baseline_claim["status"],
                        "confidence": baseline_claim["confidence"],
                        "reasoning": baseline_claim["reasoning"],
                        "qualifiers": baseline_claim.get("qualifiers", []),
                        "evidence": resolved_evidence,
                    }
                )
            report["claims"] = resolved_claims
            stored_report = {
                key: value
                for key, value in report.items()
                if key != "mappings"
            }
            stored_report["mappings"] = [
                {key: value for key, value in item.items() if key != "block"}
                for item in report["mappings"]
            ]
            store.save_json(
                task_id=target_task_id,
                artifact_kind="claim_reanchoring_report",
                filename="claim-reanchoring-report.json",
                value=stored_report,
                sensitivity="public",
            )
            store.append_event(
                target_task_id,
                "claims.reanchored",
                "counterevidence-reanchorer",
                {
                    "claim_count": report["claim_count"],
                    "matched_count": report["matched_count"],
                    "replay_passed": report["replay_passed"],
                    "content_changed_count": report["content_changed_count"],
                },
            )
        elif persist:
            report["persistence_skipped"] = "reanchoring_gate_failed"

    serializable = {
        key: value
        for key, value in report.items()
        if key != "mappings"
    }
    serializable["mappings"] = [
        {key: value for key, value in item.items() if key != "block"}
        for item in report["mappings"]
    ]
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(serializable, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return serializable


def main() -> int:
    parser = argparse.ArgumentParser(description="Re-anchor reviewed claims to current task snapshots")
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--task-id", type=UUID, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--no-persist", action="store_true")
    args = parser.parse_args()
    result = reanchor_claims(
        args.baseline,
        args.task_id,
        output_path=args.output,
        persist=not args.no_persist,
    )
    print(
        json.dumps(
            {
                "task_id": result["target_task_id"],
                "claims": result["claim_count"],
                "matched": result["matched_count"],
                "replayed": result["replay_passed"],
                "passed": result["passed"],
            },
            ensure_ascii=False,
        )
    )
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
