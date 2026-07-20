"""Evaluate F3 search coverage separately from evidentiary sufficiency."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path
from typing import Any
from uuid import UUID

from .contracts import (
    ClaimResearchTarget,
    CounterevidenceDimension,
    CounterevidencePlan,
    CounterevidenceStatus,
    QueryStrategy,
    VerificationLevel,
)
from ..environment import load_env_file
from ..task_store import TaskStore


def _provider_coverage(
    plan: CounterevidencePlan,
    discovery: dict[str, Any],
) -> tuple[dict[str, set[str]], dict[str, set[str]], dict[str, dict[str, Any]]]:
    plan_query_by_id = {query.id: query for query in plan.queries}
    completed: dict[str, set[str]] = defaultdict(set)
    successful: dict[str, set[str]] = defaultdict(set)
    query_audit: dict[str, dict[str, Any]] = {}
    for query in discovery["queries"]:
        planned = plan_query_by_id.get(query["id"])
        if planned is None:
            continue
        attempted = {item["provider"] for item in query["providers"]}
        succeeded = {
            item["provider"]
            for item in query["providers"]
            if item.get("status") in {"ok", "empty", "success"}
        }
        all_attempted = set(planned.providers) <= attempted
        if all_attempted:
            completed[planned.dimension.value].add(planned.strategy.value)
        successful[planned.dimension.value].update(succeeded)
        query_audit[planned.id] = {
            "dimension": planned.dimension.value,
            "strategy": planned.strategy.value,
            "configured_providers": planned.providers,
            "attempted_providers": sorted(attempted),
            "successful_or_empty_providers": sorted(succeeded),
            "all_configured_providers_attempted": all_attempted,
        }
    return completed, successful, query_audit


def evaluate_counterevidence(
    plan_path: Path,
    config_path: Path,
    *,
    output_path: Path | None = None,
) -> dict[str, Any]:
    load_env_file(Path(".env"))
    plan = CounterevidencePlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
    config = json.loads(config_path.read_text(encoding="utf-8"))
    if config["task_id"] != str(plan.task_id) or config["plan_id"] != plan.id:
        raise ValueError("evaluation configuration belongs to a different task or plan")

    with TaskStore() as store:
        discoveries = store.load_json_artifacts(plan.task_id, "counterevidence_search_results")
        reanchoring = store.load_json_artifacts(plan.task_id, "claim_reanchoring_report")
        reviews = store.load_json_artifacts(plan.task_id, "counterevidence_review_result")
        if not discoveries or not reanchoring or not reviews:
            raise ValueError("F3 evaluation requires search, reanchoring, and review artifacts")
        discovery = discoveries[-1]
        reanchor = reanchoring[-1]
        review = reviews[-1]
        completed, successful, query_audit = _provider_coverage(plan, discovery)
        planned_ids = {target.claim_external_id for target in plan.targets}

        with store.database.cursor() as cursor:
            state_rows = cursor.execute(
                """
                SELECT claim_external_id, dimension, verification_level, counterevidence_status
                FROM claim_research_state
                WHERE task_id = %s AND claim_external_id = ANY(%s)
                ORDER BY claim_external_id
                """,
                (plan.task_id, list(planned_ids)),
            ).fetchall()
            evidence_rows = cursor.execute(
                """
                SELECT crs.dimension, ce.relation, es.id, c.external_id,
                       a.artifact_kind, a.source_url
                FROM claim_research_state crs
                JOIN claim c ON c.id = crs.claim_id AND c.task_id = crs.task_id
                JOIN claim_evidence ce ON ce.claim_id = c.id
                JOIN evidence_span es ON es.id = ce.evidence_span_id AND es.task_id = crs.task_id
                JOIN artifact a ON a.id = es.artifact_id AND a.task_id = es.task_id
                WHERE crs.task_id = %s AND c.external_id = ANY(%s)
                """,
                (plan.task_id, list(planned_ids)),
            ).fetchall()
            gap_rows = cursor.execute(
                """
                SELECT external_id, dimension, status, claim_external_ids, gap_type
                FROM evidence_gap WHERE task_id = %s ORDER BY external_id
                """,
                (plan.task_id,),
            ).fetchall()
            conflict_rows = cursor.execute(
                """
                SELECT DISTINCT cf.id, cf.topic, cf.status, crs.dimension
                FROM conflict cf
                JOIN conflict_member cm ON cm.conflict_id = cf.id
                JOIN claim c ON c.id = cm.claim_id
                LEFT JOIN claim_research_state crs
                  ON crs.task_id = c.task_id AND crs.claim_id = c.id
                WHERE cf.task_id = %s
                """,
                (plan.task_id,),
            ).fetchall()

        state_by_id = {
            row[0]: {
                "dimension": row[1],
                "verification_level": row[2],
                "counterevidence_status": row[3],
            }
            for row in state_rows
        }
        evidence_by_dimension: dict[str, dict[str, list[str]]] = defaultdict(
            lambda: defaultdict(list)
        )
        evidence_by_claim: dict[str, list[str]] = defaultdict(list)
        search_snippet_evidence_count = 0
        for dimension, relation, evidence_id, external_id, artifact_kind, _ in evidence_rows:
            evidence_by_dimension[dimension][relation].append(str(evidence_id))
            evidence_by_claim[external_id].append(str(evidence_id))
            if artifact_kind in {"search_candidates", "counterevidence_search_results"}:
                search_snippet_evidence_count += 1
        gaps_by_dimension: dict[str, list[str]] = defaultdict(list)
        gaps_by_claim: dict[str, list[str]] = defaultdict(list)
        for external_id, dimension, status, claim_ids, _ in gap_rows:
            if status == "open":
                gaps_by_dimension[dimension].append(external_id)
                for claim_id in claim_ids:
                    gaps_by_claim[claim_id].append(external_id)
        conflicts_by_dimension: dict[str, list[dict[str, str]]] = defaultdict(list)
        for conflict_id, topic, status, dimension in conflict_rows:
            if dimension:
                conflicts_by_dimension[dimension].append(
                    {"id": str(conflict_id), "topic": topic, "status": status}
                )

        required_strategies = set(config["required_strategies"])
        minimum_providers = int(config["minimum_successful_providers_per_dimension"])
        cells = []
        dimension_process_pass = {}
        for dimension in CounterevidenceDimension:
            name = dimension.value
            claim_ids = sorted(
                target.claim_external_id for target in plan.targets if target.dimension == dimension
            )
            completed_strategies = completed[name]
            successful_providers = successful[name]
            evidence_ids = sorted(
                {
                    evidence_id
                    for relation_ids in evidence_by_dimension[name].values()
                    for evidence_id in relation_ids
                }
            )
            process_passed = (
                required_strategies <= completed_strategies
                and len(successful_providers) >= minimum_providers
                and bool(evidence_ids)
            )
            dimension_process_pass[name] = process_passed
            claim_statuses = {state_by_id[claim_id]["counterevidence_status"] for claim_id in claim_ids}
            unresolved_conflict = any(
                item["status"] in {"open", "irreducible"}
                for item in conflicts_by_dimension[name]
            )
            if unresolved_conflict or CounterevidenceStatus.CONFLICT_FOUND.value in claim_statuses:
                coverage_status = "conflict"
            elif CounterevidenceStatus.INSUFFICIENT_EVIDENCE.value in claim_statuses:
                coverage_status = "insufficient"
            elif process_passed:
                coverage_status = "covered"
            else:
                coverage_status = "unknown"
            cells.append(
                {
                    "dimension": name,
                    "claim_ids": claim_ids,
                    "required_strategies": sorted(required_strategies),
                    "completed_strategies": sorted(completed_strategies),
                    "successful_providers": sorted(successful_providers),
                    "evidence_ids": evidence_ids,
                    "supporting_evidence_ids": sorted(set(evidence_by_dimension[name]["supports"])),
                    "refuting_evidence_ids": sorted(set(evidence_by_dimension[name]["refutes"])),
                    "qualifying_evidence_ids": sorted(set(evidence_by_dimension[name]["qualifies"])),
                    "context_evidence_ids": sorted(set(evidence_by_dimension[name]["context"])),
                    "conflicts": conflicts_by_dimension[name],
                    "open_gap_ids": sorted(gaps_by_dimension[name]),
                    "process_coverage_passed": process_passed,
                    "status": coverage_status,
                }
            )

        review_by_claim = {item["external_id"]: item for item in review["claims"]}
        no_counterevidence_gates = []
        for claim_id, state in sorted(state_by_id.items()):
            if state["counterevidence_status"] != CounterevidenceStatus.NO_COUNTEREVIDENCE_FOUND.value:
                continue
            dimension = state["dimension"]
            checks = {
                "all_four_strategies_completed": required_strategies <= completed[dimension],
                "minimum_successful_providers_met": len(successful[dimension]) >= minimum_providers,
                "has_acquired_evidence": bool(evidence_by_claim[claim_id]),
                "review_decision_present": claim_id in review_by_claim,
                "selected_evidence_replayed": review["selected_evidence_count"]
                == review["replay_passed_count"],
                "baseline_evidence_reanchored": bool(reanchor.get("passed")),
                "search_snippets_not_used_as_evidence": search_snippet_evidence_count
                <= config["maximum_search_snippet_evidence_count"],
                "open_gaps_explicitly_recorded": True,
            }
            no_counterevidence_gates.append(
                {
                    "claim_external_id": claim_id,
                    "dimension": dimension,
                    "open_gap_ids": sorted(gaps_by_claim[claim_id]),
                    "checks": checks,
                    "passed": all(checks.values()),
                }
            )

        reanchoring_rate = reanchor["matched_count"] / reanchor["unique_evidence_reference_count"]
        review_replay_rate = (
            review["replay_passed_count"] / review["selected_evidence_count"]
            if review["selected_evidence_count"]
            else 0.0
        )
        finalized_statuses = {
            CounterevidenceStatus.NO_COUNTEREVIDENCE_FOUND.value,
            CounterevidenceStatus.CONFLICT_FOUND.value,
            CounterevidenceStatus.INSUFFICIENT_EVIDENCE.value,
        }
        workflow_checks = {
            "planned_claim_count": len(plan.targets) == config["expected_planned_claim_count"],
            "all_dimensions_process_covered": all(dimension_process_pass.values()),
            "reanchoring_rate": reanchoring_rate >= config["minimum_reanchoring_rate"],
            "selected_evidence_replay_rate": review_replay_rate
            >= config["minimum_selected_evidence_replay_rate"],
            "search_snippet_evidence_count": search_snippet_evidence_count
            <= config["maximum_search_snippet_evidence_count"],
            "all_planned_claims_finalized": set(state_by_id) == planned_ids
            and all(
                state["counterevidence_status"] in finalized_statuses
                for state in state_by_id.values()
            ),
            "no_counterevidence_declarations_gated": all(
                item["passed"] for item in no_counterevidence_gates
            ),
            "explicit_gap_tracking": bool(gap_rows),
            "ai_review_not_mislabeled_human": review["human_review_completed"] is False,
        }
        workflow_passed = all(workflow_checks.values())
        insufficient_claims = sorted(
            claim_id
            for claim_id, state in state_by_id.items()
            if state["counterevidence_status"] == CounterevidenceStatus.INSUFFICIENT_EVIDENCE.value
        )
        evidence_complete = not insufficient_claims and not any(row[2] == "open" for row in gap_rows)
        external_publication_ready = evidence_complete and review["human_review_completed"] is True
        score = {
            "schema_version": "0.1.0",
            "evaluation_id": config["id"],
            "task_id": str(plan.task_id),
            "plan_id": plan.id,
            "as_of": plan.as_of,
            "workflow_checks": workflow_checks,
            "workflow_passed": workflow_passed,
            "research_process_coverage_complete": all(dimension_process_pass.values()),
            "evidence_complete": evidence_complete,
            "external_publication_ready": external_publication_ready,
            "human_review_completed": review["human_review_completed"],
            "planned_claim_count": len(plan.targets),
            "finalized_planned_claim_count": len(state_by_id),
            "insufficient_claim_ids": insufficient_claims,
            "no_counterevidence_claim_ids": [
                item["claim_external_id"] for item in no_counterevidence_gates
            ],
            "open_gap_count": sum(row[2] == "open" for row in gap_rows),
            "resolved_conflict_count": sum(row[2] == "resolved" for row in conflict_rows),
            "search_snippet_evidence_count": search_snippet_evidence_count,
            "reanchoring_rate": reanchoring_rate,
            "selected_evidence_replay_rate": review_replay_rate,
            "coverage_matrix": cells,
            "no_counterevidence_gates": no_counterevidence_gates,
            "query_audit": query_audit,
            "limitations": [
                "Workflow pass means the F3 process executed and its declarations were gated; it does not mean every material claim is independently verified.",
                "AI-assisted review is internal and is not labeled as human review.",
                "Open evidence gaps remain visible and prevent an external-publication-ready result.",
            ],
        }
        score["expectations_passed"] = (
            workflow_passed == config["expected_workflow_passed"]
            and external_publication_ready == config["expected_external_publication_ready"]
        )
        artifact_id, _, digest = store.save_json(
            task_id=plan.task_id,
            artifact_kind="counterevidence_coverage_report",
            filename="counterevidence-coverage-report.json",
            value=score,
            sensitivity="public",
        )
        score["artifact_id"] = str(artifact_id)
        score["sha256"] = digest
        for target in plan.targets:
            state = state_by_id[target.claim_external_id]
            updated = target.model_copy(
                update={
                    "verification_level": VerificationLevel(state["verification_level"]),
                    "counterevidence_status": CounterevidenceStatus(
                        state["counterevidence_status"]
                    ),
                }
            )
            store.upsert_claim_research_state(
                task_id=plan.task_id,
                target=updated,
                coverage_artifact_id=artifact_id,
            )
        store.append_event(
            plan.task_id,
            "counterevidence.coverage_evaluated",
            "counterevidence-evaluator",
            {
                "workflow_passed": workflow_passed,
                "evidence_complete": evidence_complete,
                "external_publication_ready": external_publication_ready,
                "insufficient_claim_ids": insufficient_claims,
                "open_gap_count": score["open_gap_count"],
                "artifact_id": str(artifact_id),
            },
        )
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(score, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return score


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate F3 counterevidence coverage and gates")
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    score = evaluate_counterevidence(args.plan, args.config, output_path=args.output)
    print(
        json.dumps(
            {
                "task_id": score["task_id"],
                "workflow_passed": score["workflow_passed"],
                "evidence_complete": score["evidence_complete"],
                "external_publication_ready": score["external_publication_ready"],
                "insufficient_claim_ids": score["insufficient_claim_ids"],
                "open_gap_count": score["open_gap_count"],
                "expectations_passed": score["expectations_passed"],
            },
            ensure_ascii=False,
        )
    )
    return 0 if score["expectations_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
