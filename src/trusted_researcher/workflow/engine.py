"""Database-backed checkpoint runner with deterministic resume semantics."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from time import perf_counter
from typing import Any, Callable
from uuid import UUID

from .contracts import StageResult, WorkflowExecutionResult, WorkflowStage
from ..task_store import TaskStore


@dataclass(frozen=True, slots=True)
class StageContext:
    task_id: UUID
    workflow_run_id: UUID
    workflow_id: str
    stage: WorkflowStage
    attempt_no: int
    prior_outputs: dict[str, list[UUID]]
    store: TaskStore


class InjectedInterruption(RuntimeError):
    """Testable process-interruption boundary carrying already-persisted outputs."""

    def __init__(
        self,
        stage: WorkflowStage,
        *,
        partial_output_artifact_ids: list[UUID] | None = None,
        metrics: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f"injected interruption at {stage.value}")
        self.stage = stage
        self.partial_output_artifact_ids = partial_output_artifact_ids or []
        self.metrics = metrics or {}


StageExecutor = Callable[[StageContext], StageResult]


def _digest(value: Any) -> str:
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class CheckpointedWorkflow:
    def __init__(
        self,
        *,
        store: TaskStore,
        task_id: UUID,
        workflow_id: str,
        spec_payload: dict[str, Any],
        executors: dict[WorkflowStage, StageExecutor],
    ) -> None:
        missing = set(WorkflowStage) - set(executors)
        if missing:
            raise ValueError(f"workflow executors missing stages: {sorted(item.value for item in missing)}")
        self.store = store
        self.task_id = task_id
        self.workflow_id = workflow_id
        self.spec_payload = spec_payload
        self.executors = executors

    def run(self) -> WorkflowExecutionResult:
        spec_sha256 = _digest(self.spec_payload)
        workflow_run_id, existing_status = self.store.start_or_resume_workflow(
            task_id=self.task_id,
            workflow_id=self.workflow_id,
            spec_sha256=spec_sha256,
        )
        outputs: dict[str, list[UUID]] = {}
        completed: list[WorkflowStage] = []
        skipped: list[WorkflowStage] = []
        if existing_status == "completed":
            # The checkpoint loop still reconstructs stage outputs without executing work.
            pass
        for stage in WorkflowStage:
            input_sha256 = _digest(
                {
                    "spec_sha256": spec_sha256,
                    "stage": stage.value,
                    "prior_outputs": {
                        name: [str(item) for item in artifact_ids]
                        for name, artifact_ids in outputs.items()
                    },
                }
            )
            idempotency_key = f"{self.workflow_id}:{spec_sha256}:{stage.value}"
            checkpoint = self.store.begin_workflow_checkpoint(
                task_id=self.task_id,
                workflow_run_id=workflow_run_id,
                stage=stage.value,
                idempotency_key=idempotency_key,
                input_sha256=input_sha256,
            )
            if checkpoint["skip"]:
                outputs[stage.value] = list(checkpoint["output_artifact_ids"])
                completed.append(stage)
                skipped.append(stage)
                continue
            operation_run_id, attempt_no = self.store.start_operation_run(
                task_id=self.task_id,
                workflow_run_id=workflow_run_id,
                stage=stage.value,
                component_type="workflow",
                component_name="checkpoint-engine",
                operation=f"execute_{stage.value}",
                idempotency_key=idempotency_key,
                input_artifact_ids=[item for values in outputs.values() for item in values],
                metadata={"checkpoint_id": str(checkpoint["checkpoint_id"])},
            )
            started = perf_counter()
            context = StageContext(
                task_id=self.task_id,
                workflow_run_id=workflow_run_id,
                workflow_id=self.workflow_id,
                stage=stage,
                attempt_no=checkpoint["attempt_count"],
                prior_outputs=outputs,
                store=self.store,
            )
            try:
                stage_result = self.executors[stage](context)
            except InjectedInterruption as error:
                latency_ms = (perf_counter() - started) * 1000
                self.store.finish_operation_run(
                    task_id=self.task_id,
                    operation_run_id=operation_run_id,
                    status="interrupted",
                    latency_ms=latency_ms,
                    output_artifact_ids=error.partial_output_artifact_ids,
                    error_code="injected_interruption",
                    metadata={"fault_point": "after_output_before_checkpoint"},
                )
                self.store.finish_workflow_checkpoint(
                    task_id=self.task_id,
                    workflow_run_id=workflow_run_id,
                    checkpoint_id=checkpoint["checkpoint_id"],
                    status="interrupted",
                    output_artifact_ids=error.partial_output_artifact_ids,
                    metrics=error.metrics,
                    error_code="injected_interruption",
                )
                self.store.append_event(
                    self.task_id,
                    "workflow.stage_interrupted",
                    "checkpoint-engine",
                    {
                        "workflow_run_id": str(workflow_run_id),
                        "stage": stage.value,
                        "attempt": attempt_no,
                        "partial_output_artifact_ids": [
                            str(item) for item in error.partial_output_artifact_ids
                        ],
                    },
                )
                raise
            except Exception as error:
                latency_ms = (perf_counter() - started) * 1000
                error_code = type(error).__name__
                self.store.finish_operation_run(
                    task_id=self.task_id,
                    operation_run_id=operation_run_id,
                    status="failed",
                    latency_ms=latency_ms,
                    error_code=error_code,
                )
                self.store.finish_workflow_checkpoint(
                    task_id=self.task_id,
                    workflow_run_id=workflow_run_id,
                    checkpoint_id=checkpoint["checkpoint_id"],
                    status="failed",
                    output_artifact_ids=[],
                    metrics={},
                    error_code=error_code,
                )
                self.store.finish_workflow_run(
                    task_id=self.task_id, workflow_run_id=workflow_run_id, status="failed"
                )
                raise
            latency_ms = (perf_counter() - started) * 1000
            self.store.finish_operation_run(
                task_id=self.task_id,
                operation_run_id=operation_run_id,
                status=stage_result.operation_status,
                latency_ms=latency_ms,
                output_artifact_ids=stage_result.output_artifact_ids,
                items_out=len(stage_result.output_artifact_ids),
                metadata=stage_result.metrics,
            )
            self.store.finish_workflow_checkpoint(
                task_id=self.task_id,
                workflow_run_id=workflow_run_id,
                checkpoint_id=checkpoint["checkpoint_id"],
                status="completed",
                output_artifact_ids=stage_result.output_artifact_ids,
                metrics=stage_result.metrics,
            )
            outputs[stage.value] = stage_result.output_artifact_ids
            completed.append(stage)
            self.store.append_event(
                self.task_id,
                "workflow.stage_completed",
                "checkpoint-engine",
                {
                    "workflow_run_id": str(workflow_run_id),
                    "stage": stage.value,
                    "attempt": attempt_no,
                    "operation_status": stage_result.operation_status,
                    "output_artifact_ids": [str(item) for item in stage_result.output_artifact_ids],
                },
            )
        self.store.finish_workflow_run(
            task_id=self.task_id, workflow_run_id=workflow_run_id, status="completed"
        )
        self.store.append_event(
            self.task_id,
            "workflow.completed",
            "checkpoint-engine",
            {"workflow_run_id": str(workflow_run_id), "workflow_id": self.workflow_id},
        )
        return WorkflowExecutionResult(
            task_id=self.task_id,
            workflow_run_id=workflow_run_id,
            workflow_id=self.workflow_id,
            status="completed",
            completed_stages=completed,
            skipped_stages=skipped,
            stage_outputs=outputs,
        )
