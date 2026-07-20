"""Executable F5 acceptance suite for recovery, observability, and redaction."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from time import perf_counter
from typing import Any
from uuid import UUID

from ..environment import load_env_file
from ..governance import AccessPurpose
from ..redaction.projector import ArtifactAccessService
from ..task_store import TaskStore
from .contracts import StageResult, WorkflowStage
from .engine import CheckpointedWorkflow, InjectedInterruption, StageContext


SYNTHETIC_SENSITIVE_RECORD = {
    "email": "alice.synthetic@example.test",
    "phone": "+86 13800138000",
    "token": "sk-SYNTHETIC-ONLY-000000000000",
    "identity_document": "11010519491231002X",
    "private_code_identifier": "PRIVATE_CODE_ID=OMEGA_INTERNAL_42",
}

COMPONENTS: dict[WorkflowStage, tuple[str, str]] = {
    WorkflowStage.PLANNING: ("workflow", "deterministic-planner-v0.1"),
    WorkflowStage.DISCOVERY: ("provider", "synthetic-provider-router-v0.1"),
    WorkflowStage.ACQUISITION: ("browser", "synthetic-browser-v0.1"),
    WorkflowStage.PARSING: ("parser", "synthetic-parser-v0.1"),
    WorkflowStage.SOURCE_ASSESSMENT: ("parser", "synthetic-source-assessor-v0.1"),
    WorkflowStage.CLAIM_GENERATION: ("model", "synthetic-local-model-v0.1"),
    WorkflowStage.COUNTEREVIDENCE: ("provider", "synthetic-counter-search-v0.1"),
    WorkflowStage.VALIDATION: ("parser", "synthetic-claim-gates-v0.1"),
    WorkflowStage.REPORT: ("workflow", "synthetic-report-builder-v0.1"),
}


def _sha256(value: Any) -> str:
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _all_prior_outputs(context: StageContext) -> list[UUID]:
    return [artifact_id for values in context.prior_outputs.values() for artifact_id in values]


def _save_stage_artifact(context: StageContext, payload: dict[str, Any]) -> UUID:
    artifact_id, _, _ = context.store.save_json(
        task_id=context.task_id,
        artifact_kind=f"f5_stage_{context.stage.value}",
        filename=f"{context.stage.value}.json",
        value=payload,
        sensitivity="internal",
    )
    return artifact_id


def _run_discovery(context: StageContext) -> StageResult:
    inputs = _all_prior_outputs(context)
    partial_id = _save_stage_artifact(
        context,
        {
            "stage": context.stage.value,
            "provider": "synthetic-primary",
            "result_ids": ["partial-result-1"],
        },
    )
    failed_id, _ = context.store.start_operation_run(
        task_id=context.task_id,
        workflow_run_id=context.workflow_run_id,
        stage=context.stage.value,
        component_type="provider",
        component_name="synthetic-primary",
        operation="search",
        idempotency_key=f"{context.workflow_id}:discovery:primary",
        input_artifact_ids=inputs,
        items_in=1,
        metadata={"provider_version": "fixture-v0.1"},
    )
    context.store.finish_operation_run(
        task_id=context.task_id,
        operation_run_id=failed_id,
        status="failed",
        latency_ms=1.0,
        output_artifact_ids=[partial_id],
        items_out=1,
        error_code="synthetic_provider_timeout",
        metadata={"output_preserved": True, "fallback_selected": "synthetic-secondary"},
    )
    fallback_payload = {
        "stage": context.stage.value,
        "provider": "synthetic-secondary",
        "result_ids": ["fallback-result-1"],
    }
    fallback_id, _, _ = context.store.save_json(
        task_id=context.task_id,
        artifact_kind="f5_stage_discovery_fallback",
        filename="discovery-fallback.json",
        value=fallback_payload,
        sensitivity="internal",
    )
    fallback_run_id, _ = context.store.start_operation_run(
        task_id=context.task_id,
        workflow_run_id=context.workflow_run_id,
        stage=context.stage.value,
        component_type="provider",
        component_name="synthetic-secondary",
        operation="search_fallback",
        idempotency_key=f"{context.workflow_id}:discovery:secondary",
        input_artifact_ids=inputs + [partial_id],
        items_in=1,
        metadata={"provider_version": "fixture-v0.1", "fallback_for": "synthetic-primary"},
    )
    context.store.finish_operation_run(
        task_id=context.task_id,
        operation_run_id=fallback_run_id,
        status="succeeded",
        latency_ms=1.0,
        output_artifact_ids=[fallback_id],
        items_out=1,
        metadata={"fallback_used": True},
    )
    return StageResult(
        output_artifact_ids=[partial_id, fallback_id],
        operation_status="degraded",
        metrics={
            "fallback_used": True,
            "failed_provider": "synthetic-primary",
            "selected_provider": "synthetic-secondary",
            "partial_output_preserved": True,
        },
    )


def _make_stage_executor(interruption_stage: WorkflowStage):
    def execute(context: StageContext) -> StageResult:
        if context.stage == WorkflowStage.DISCOVERY:
            return _run_discovery(context)
        inputs = _all_prior_outputs(context)
        component_type, component_name = COMPONENTS[context.stage]
        operation_id, operation_attempt = context.store.start_operation_run(
            task_id=context.task_id,
            workflow_run_id=context.workflow_run_id,
            stage=context.stage.value,
            component_type=component_type,
            component_name=component_name,
            operation=f"synthetic_{context.stage.value}",
            idempotency_key=f"{context.workflow_id}:{context.stage.value}:component",
            input_artifact_ids=inputs,
            items_in=len(inputs),
            metadata=(
                {
                    "governance_decision": "local_processing",
                    "model_version": "synthetic-local-model-v0.1",
                    "prompt_template_sha256": _sha256("f5 deterministic claim prompt v0.1"),
                }
                if context.stage == WorkflowStage.CLAIM_GENERATION
                else {"component_version": component_name}
            ),
        )
        started = perf_counter()
        payload = {
            "stage": context.stage.value,
            "deterministic_result": f"result-for-{context.stage.value}",
            "input_artifact_ids": [str(item) for item in inputs],
        }
        artifact_id = _save_stage_artifact(context, payload)
        if context.stage == WorkflowStage.CLAIM_GENERATION:
            model_run_id = context.store.start_model_run(
                task_id=context.task_id,
                provider="local-synthetic",
                model="f5-fixture-v0.1",
                purpose="f5_claim_generation_validation",
                prompt_template_sha256=_sha256("f5 deterministic claim prompt v0.1"),
                input_artifact_ids=inputs,
                raw_sensitive_data_sent=False,
                policy_decision={"allowed": True, "reason_code": "local_processing"},
                request_metadata={"model_version": "f5-fixture-v0.1"},
            )
            context.store.finish_model_run(
                task_id=context.task_id,
                model_run_id=model_run_id,
                output_artifact_id=artifact_id,
                latency_ms=1.0,
                input_tokens=32,
                prompt_cache_hit_tokens=0,
                prompt_cache_miss_tokens=32,
                output_tokens=16,
                total_tokens=48,
                estimated_cost=0.0,
                cost_currency="USD",
                cost_basis="synthetic_fixture_no_charge",
            )
        context.store.finish_operation_run(
            task_id=context.task_id,
            operation_run_id=operation_id,
            status="succeeded",
            latency_ms=(perf_counter() - started) * 1000,
            output_artifact_ids=[artifact_id],
            items_out=1,
            input_tokens=32 if component_type == "model" else None,
            output_tokens=16 if component_type == "model" else None,
            estimated_cost=0.0 if component_type == "model" else None,
            cost_currency="USD" if component_type == "model" else None,
            metadata={"operation_attempt": operation_attempt},
        )
        if context.stage == interruption_stage and context.attempt_no == 1:
            raise InjectedInterruption(
                context.stage,
                partial_output_artifact_ids=[artifact_id],
                metrics={"fault_point": "after_output_before_checkpoint"},
            )
        return StageResult(
            output_artifact_ids=[artifact_id],
            metrics={"component_type": component_type, "component_name": component_name},
        )

    return execute


def _run_interruption_scenario(
    store: TaskStore,
    *,
    spec: dict[str, Any],
    interruption_stage: WorkflowStage,
) -> dict[str, Any]:
    task_id = store.create_task(
        title=f"F5 recovery validation: {interruption_stage.value}",
        task_type="f5_validation",
        sensitivity="internal",
        created_by="f5-validator",
        policy={"fixture": True, "interruption_stage": interruption_stage.value},
    )
    workflow_id = f"{spec['workflow_id_prefix']}:{interruption_stage.value}"
    stage_executor = _make_stage_executor(interruption_stage)
    workflow = CheckpointedWorkflow(
        store=store,
        task_id=task_id,
        workflow_id=workflow_id,
        spec_payload={"spec": spec, "interruption_stage": interruption_stage.value},
        executors={stage: stage_executor for stage in WorkflowStage},
    )
    interrupted = False
    try:
        workflow.run()
    except InjectedInterruption as error:
        interrupted = error.stage == interruption_stage
    if not interrupted:
        raise AssertionError(f"expected interruption at {interruption_stage.value}")
    resumed = workflow.run()
    stage_count_after_resume = store.artifact_kind_count(
        task_id=task_id, artifact_kind=f"f5_stage_{interruption_stage.value}"
    )
    fully_replayed = workflow.run()
    stage_count_after_replay = store.artifact_kind_count(
        task_id=task_id, artifact_kind=f"f5_stage_{interruption_stage.value}"
    )
    observability = store.observability_summary(task_id=task_id)
    checkpoint = next(
        item for item in observability["checkpoints"] if item["stage"] == interruption_stage.value
    )
    operation_names = {
        (item["component_name"], item["status"]): item for item in observability["operations"]
    }
    fallback_visible = (
        ("synthetic-primary", "failed") in operation_names
        and ("synthetic-secondary", "succeeded") in operation_names
    )
    assertions = {
        "interruption_observed": interrupted,
        "resume_completed": resumed.status == "completed",
        "prior_stages_skipped_on_resume": len(resumed.skipped_stages)
        == list(WorkflowStage).index(interruption_stage),
        "target_attempt_count_is_two": checkpoint["attempt_count"] == 2,
        "target_artifact_deduplicated": stage_count_after_resume == 1,
        "completed_replay_skips_all_stages": len(fully_replayed.skipped_stages) == len(WorkflowStage),
        "completed_replay_creates_no_duplicate": stage_count_after_replay == 1,
        "provider_failure_and_fallback_visible": fallback_visible,
        "provider_partial_output_preserved": store.artifact_kind_count(
            task_id=task_id, artifact_kind="f5_stage_discovery"
        )
        == 1,
        "model_trace_complete": observability["model_trace_complete"],
    }
    if not all(assertions.values()):
        raise AssertionError({key: value for key, value in assertions.items() if not value})
    return {
        "task_id": str(task_id),
        "interruption_stage": interruption_stage.value,
        "assertions": assertions,
        "checkpoint_attempt_count": checkpoint["attempt_count"],
        "resume_skipped_stages": [stage.value for stage in resumed.skipped_stages],
        "replay_skipped_stage_count": len(fully_replayed.skipped_stages),
        "observability": observability,
    }


def _run_redaction_scenario(store: TaskStore) -> dict[str, Any]:
    owner = "f5-sensitive-owner"
    task_id = store.create_task(
        title="F5 synthetic sensitive projection validation",
        task_type="f5_validation",
        sensitivity="confidential",
        created_by=owner,
        policy={"fixture": True, "synthetic_values_only": True},
    )
    store.add_task_member(
        task_id=task_id, principal_id="f5-analyst", role="analyst", can_view_raw=True
    )
    store.add_task_member(
        task_id=task_id, principal_id="f5-viewer", role="viewer", can_view_raw=False
    )
    raw_artifact_id, _, raw_sha256 = store.save_json(
        task_id=task_id,
        artifact_kind="f5_synthetic_sensitive_raw",
        filename="synthetic-sensitive-record.json",
        value=SYNTHETIC_SENSITIVE_RECORD,
        sensitivity="confidential",
        access_policy={"raw_analysis_roles": ["owner", "analyst"]},
    )
    evidence_id = store.add_evidence_span(
        task_id=task_id,
        artifact_id=raw_artifact_id,
        exact_quote=SYNTHETIC_SENSITIVE_RECORD["email"],
        locator={"json_pointer": "/email"},
    )
    claim_id = store.add_claim(
        task_id=task_id,
        external_id="F5-SENSITIVE-C001",
        statement="Synthetic record contains a private identifier.",
        status="proposed",
        confidence=1.0,
        reasoning="Sensitivity propagation fixture.",
        qualifiers=["synthetic fixture only"],
    )
    store.link_claim_evidence(claim_id, evidence_id, "supports")
    store.append_event(
        task_id,
        "f5.synthetic_sensitive_log_fixture",
        "f5-validator",
        {"record": SYNTHETIC_SENSITIVE_RECORD},
    )
    service = ArtifactAccessService(store)
    raw_read = service.read(
        task_id=task_id,
        artifact_id=raw_artifact_id,
        principal_id="f5-analyst",
        purpose=AccessPurpose.ANALYSIS,
        raw_requested=True,
    )
    projections: dict[str, dict[str, Any]] = {}
    for purpose in (AccessPurpose.DISPLAY, AccessPurpose.EXPORT, AccessPurpose.LOG):
        result = service.read(
            task_id=task_id,
            artifact_id=raw_artifact_id,
            principal_id="f5-viewer",
            purpose=purpose,
            raw_requested=False,
        )
        projections[purpose.value] = result
    denied = False
    try:
        service.read(
            task_id=task_id,
            artifact_id=raw_artifact_id,
            principal_id="f5-viewer",
            purpose=AccessPurpose.ANALYSIS,
            raw_requested=True,
        )
    except PermissionError:
        denied = True
    raw_after = store.load_artifact_bytes(task_id, raw_artifact_id)
    raw_after_sha256 = hashlib.sha256(raw_after).hexdigest()
    projected_texts = {
        purpose: result["content"].decode("utf-8") for purpose, result in projections.items()
    }
    raw_literals = list(SYNTHETIC_SENSITIVE_RECORD.values())
    placeholders = {
        "[REDACTED:EMAIL]",
        "[REDACTED:PHONE]",
        "[REDACTED:TOKEN]",
        "[REDACTED:IDENTITY_DOCUMENT]",
        "[REDACTED:PRIVATE_CODE_ID]",
    }
    with store.database.cursor() as cursor:
        sensitivity_row = cursor.execute(
            """
            SELECT task.sensitivity, artifact.sensitivity, evidence.sensitivity, claim.sensitivity
            FROM research_task AS task
            JOIN artifact ON artifact.task_id = task.id AND artifact.id = %s
            JOIN evidence_span AS evidence ON evidence.task_id = task.id AND evidence.id = %s
            JOIN claim ON claim.task_id = task.id AND claim.id = %s
            WHERE task.id = %s
            """,
            (raw_artifact_id, evidence_id, claim_id, task_id),
        ).fetchone()
        projection_rows = cursor.execute(
            """
            SELECT audience, rules_sha256, source_sha256, projected_sha256,
                   redaction_counts, generator_version
            FROM redaction_projection WHERE task_id = %s ORDER BY audience
            """,
            (task_id,),
        ).fetchall()
        event_payloads = cursor.execute(
            "SELECT payload::text FROM task_event WHERE task_id = %s",
            (task_id,),
        ).fetchall()
        operation_metadata = cursor.execute(
            "SELECT metadata::text FROM operation_run WHERE task_id = %s",
            (task_id,),
        ).fetchall()
    audit_text = "\n".join(row[0] for row in event_payloads + operation_metadata)
    assertions = {
        "authorized_analysis_reads_exact_raw": raw_read["content"] == raw_after,
        "unauthorized_raw_analysis_denied": denied,
        "display_export_log_use_projection": all(
            result["decision"]["use_projection"] for result in projections.values()
        ),
        "all_sensitive_literals_absent_from_projections": all(
            literal not in text for text in projected_texts.values() for literal in raw_literals
        ),
        "all_pattern_placeholders_present": all(
            placeholder in text for text in projected_texts.values() for placeholder in placeholders
        ),
        "source_artifact_not_overwritten": raw_sha256 == raw_after_sha256,
        "sensitivity_propagates_to_evidence_and_claim": sensitivity_row
        == ("confidential", "confidential", "confidential", "confidential"),
        "projection_relations_complete": len(projection_rows) == 3
        and all(all(row[index] for index in (1, 2, 3, 5)) for row in projection_rows),
        "audit_and_operation_metadata_do_not_leak_literals": all(
            literal not in audit_text for literal in raw_literals
        ),
    }
    if not all(assertions.values()):
        raise AssertionError({key: value for key, value in assertions.items() if not value})
    return {
        "task_id": str(task_id),
        "source_artifact_id": str(raw_artifact_id),
        "source_sha256": raw_sha256,
        "projection_artifact_ids": {
            purpose: str(result["selected_artifact_id"]) for purpose, result in projections.items()
        },
        "assertions": assertions,
        "projection_metadata": [
            {
                "audience": row[0],
                "rules_sha256": row[1],
                "source_sha256": row[2],
                "projected_sha256": row[3],
                "redaction_counts": row[4],
                "generator_version": row[5],
            }
            for row in projection_rows
        ],
        "observability": store.observability_summary(task_id=task_id),
    }


def run_validation(spec_path: Path) -> dict[str, Any]:
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    with TaskStore() as store:
        interruption_results = [
            _run_interruption_scenario(
                store, spec=spec, interruption_stage=WorkflowStage(stage_name)
            )
            for stage_name in spec["interruption_stages"]
        ]
        redaction_result = _run_redaction_scenario(store)
    acceptance = {
        "acquisition_interruption_recovers": interruption_results[0]["assertions"][
            "resume_completed"
        ],
        "parsing_interruption_recovers": interruption_results[1]["assertions"]["resume_completed"],
        "claim_interruption_recovers": interruption_results[2]["assertions"]["resume_completed"],
        "no_duplicate_stage_artifacts": all(
            result["assertions"]["completed_replay_creates_no_duplicate"]
            for result in interruption_results
        ),
        "provider_fault_fallback_auditable": all(
            result["assertions"]["provider_failure_and_fallback_visible"]
            for result in interruption_results
        ),
        "model_calls_traceable": all(
            result["assertions"]["model_trace_complete"] for result in interruption_results
        ),
        "raw_analysis_and_redacted_outputs_enforced": all(
            redaction_result["assertions"].values()
        ),
    }
    return {
        "version": spec["version"],
        "status": "passed" if all(acceptance.values()) else "failed",
        "spec_sha256": _sha256(spec),
        "acceptance": acceptance,
        "interruption_scenarios": interruption_results,
        "redaction_scenario": redaction_result,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--spec",
        type=Path,
        default=Path("evals/f5/f5_validation_v0.1.json"),
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("evals/f5/results/f5-validation-result-v0.1.json"),
    )
    args = parser.parse_args()
    load_env_file(Path(".env"))
    result = run_validation(args.spec)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "status": result["status"],
                "acceptance": result["acceptance"],
                "output": str(args.output),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
