"""Persist a frozen counterevidence plan and initialize claim research state."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from .contracts import CounterevidencePlan
from ..environment import load_env_file
from ..task_store import TaskStore


def query_spec_hash(query: Any) -> str:
    payload = json.dumps(query.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def persist_plan(plan_path: Path, *, output_path: Path | None = None) -> dict[str, Any]:
    load_env_file(Path(".env"))
    plan = CounterevidencePlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
    with TaskStore() as store:
        with store.database.cursor() as cursor:
            current_claims = {
                row[0]
                for row in cursor.execute(
                    "SELECT external_id FROM claim WHERE task_id = %s",
                    (plan.task_id,),
                ).fetchall()
            }
        expected_claims = {target.claim_external_id for target in plan.targets}
        missing = sorted(expected_claims - current_claims)
        if missing:
            raise ValueError(f"counterevidence plan claims are not anchored in task: {missing}")
        plan_artifact_id, _, plan_sha256 = store.save_json(
            task_id=plan.task_id,
            artifact_kind="counterevidence_plan",
            filename="counterevidence-plan.json",
            value=plan.model_dump(mode="json"),
            sensitivity="public",
        )
        query_rows = []
        for query in plan.queries:
            spec_hash = query_spec_hash(query)
            database_id = store.upsert_counterevidence_query(
                task_id=plan.task_id,
                query=query,
                spec_hash=spec_hash,
            )
            query_rows.append(
                {
                    "external_id": query.id,
                    "database_id": str(database_id),
                    "dimension": query.dimension.value,
                    "strategy": query.strategy.value,
                    "spec_hash": spec_hash,
                }
            )
        for target in plan.targets:
            store.upsert_claim_research_state(task_id=plan.task_id, target=target)
        store.append_event(
            plan.task_id,
            "counterevidence.planned",
            "counterevidence-planner",
            {
                "plan_id": plan.id,
                "target_count": len(plan.targets),
                "query_count": len(plan.queries),
                "plan_artifact_id": str(plan_artifact_id),
            },
        )
    result = {
        "schema_version": "0.1.0",
        "plan_id": plan.id,
        "task_id": str(plan.task_id),
        "plan_artifact_id": str(plan_artifact_id),
        "plan_sha256": plan_sha256,
        "target_count": len(plan.targets),
        "query_count": len(plan.queries),
        "dimensions": sorted({target.dimension.value for target in plan.targets}),
        "queries": query_rows,
        "passed": len(plan.targets) == 7 and len(plan.queries) == 20,
    }
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Persist a frozen counterevidence plan")
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = persist_plan(args.plan, output_path=args.output)
    print(json.dumps({key: result[key] for key in ("task_id", "target_count", "query_count", "passed")}, ensure_ascii=False))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
