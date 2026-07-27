"""Task-scoped PostgreSQL metadata and MinIO immutable artifact storage."""

from __future__ import annotations

import hashlib
import json
import os
import re
from io import BytesIO
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import psycopg
from minio import Minio

if TYPE_CHECKING:
    from .counterevidence.contracts import (
        ClaimResearchTarget,
        CounterevidenceAttempt,
        CounterevidenceQuery,
        EvidenceGap,
    )
    from .source_quality.contracts import SourceDocument


_SAFE_FILENAME = re.compile(r"[^a-zA-Z0-9._-]+")


def artifact_object_key(task_id: UUID, artifact_id: UUID, filename: str) -> str:
    safe_name = _SAFE_FILENAME.sub("-", filename.strip()).strip(".-") or "artifact.bin"
    return f"tasks/{task_id}/artifacts/{artifact_id}/{safe_name}"


def _prepare_dataset_records(
    records: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Return collision-safe records without dropping or overwriting input rows.

    Upstream block identifiers are only unique within their source document, so
    a task-wide dataset can legitimately contain the same ``record_key`` more
    than once.  PostgreSQL requires keys to be unique within one dataset.  Keep
    the first occurrence unchanged and deterministically disambiguate later
    occurrences, while recording the original key in provenance for replay.
    """

    base_keys = [
        str(item.get("record_key") or f"row-{index + 1:08d}")
        for index, item in enumerate(records)
    ]
    reserved_keys = set(base_keys)
    assigned_keys: set[str] = set()
    occurrences: dict[str, int] = {}
    prepared: list[dict[str, Any]] = []
    collision_count = 0

    for index, (item, base_key) in enumerate(zip(records, base_keys, strict=True)):
        ordinal = occurrences.get(base_key, 0) + 1
        occurrences[base_key] = ordinal
        record_key = base_key
        if record_key in assigned_keys:
            collision_count += 1
            suffix = 0
            while True:
                suffix += 1
                discriminator = (
                    f"#duplicate-{ordinal:08d}"
                    if suffix == 1
                    else f"#duplicate-{ordinal:08d}-{suffix}"
                )
                candidate = f"{base_key}{discriminator}"
                if candidate not in reserved_keys and candidate not in assigned_keys:
                    record_key = candidate
                    break

        assigned_keys.add(record_key)
        prepared_item = dict(item)
        # Normalize bare records into the same envelope without changing their
        # queryable JSON value when storage metadata is added below.
        prepared_item["record"] = item.get("record", item)
        prepared_item["record_key"] = record_key
        if record_key != base_key:
            provenance = dict(item.get("provenance") or {})
            provenance["record_key_collision"] = {
                "original_record_key": base_key,
                "occurrence": ordinal,
                "input_position": index,
                "strategy": "deterministic_suffix",
            }
            prepared_item["provenance"] = provenance
            quality = dict(item.get("quality") or {})
            quality["record_key_disambiguated"] = True
            prepared_item["quality"] = quality
        prepared.append(prepared_item)

    return prepared, collision_count


class TaskStore:
    def __init__(self) -> None:
        self.bucket = os.environ.get("MINIO_BUCKET", "research-artifacts")
        self.database = psycopg.connect(
            host=os.environ.get("POSTGRES_HOST", "127.0.0.1"),
            port=int(os.environ.get("POSTGRES_PORT", "55432")),
            dbname=os.environ.get("POSTGRES_DB", "trusted_researcher"),
            user=os.environ.get("POSTGRES_USER", "trusted_researcher"),
            password=os.environ["POSTGRES_PASSWORD"],
            autocommit=True,
        )
        self.objects = Minio(
            os.environ.get("MINIO_ENDPOINT", f"127.0.0.1:{os.environ.get('MINIO_API_PORT', '9000')}"),
            access_key=os.environ["MINIO_ROOT_USER"],
            secret_key=os.environ["MINIO_ROOT_PASSWORD"],
            secure=os.environ.get("MINIO_SECURE", "false").lower() == "true",
        )
        if not self.objects.bucket_exists(self.bucket):
            self.objects.make_bucket(self.bucket)

    def close(self) -> None:
        self.database.close()

    def __enter__(self) -> "TaskStore":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def create_task(
        self,
        *,
        title: str,
        task_type: str,
        sensitivity: str,
        created_by: str,
        policy: dict[str, Any],
    ) -> UUID:
        with self.database.cursor() as cursor:
            task_id = cursor.execute(
                """
                INSERT INTO research_task (title, task_type, sensitivity, created_by, policy)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING id
                """,
                (title, task_type, sensitivity, created_by, json.dumps(policy, ensure_ascii=False)),
            ).fetchone()[0]
            cursor.execute(
                """
                INSERT INTO task_member (task_id, principal_id, role, can_view_raw)
                VALUES (%s, %s, 'owner', true)
                ON CONFLICT (task_id, principal_id) DO UPDATE SET
                    role = 'owner', can_view_raw = true
                """,
                (task_id, created_by),
            )
        self.append_event(task_id, "task.created", created_by, {"task_type": task_type})
        return task_id

    def set_task_status(self, task_id: UUID, status: str) -> None:
        completed = status in {"completed", "failed"}
        with self.database.cursor() as cursor:
            cursor.execute(
                """
                UPDATE research_task
                SET status = %s, completed_at = CASE WHEN %s THEN now() ELSE completed_at END
                WHERE id = %s
                """,
                (status, completed, task_id),
            )

    def append_event(self, task_id: UUID, event_type: str, actor_id: str, payload: dict[str, Any]) -> None:
        with self.database.cursor() as cursor:
            sensitivity = cursor.execute(
                "SELECT sensitivity FROM research_task WHERE id = %s", (task_id,)
            ).fetchone()
            if sensitivity is None:
                raise KeyError(f"unknown task: {task_id}")
            stored_payload = payload
            if sensitivity[0] != "public":
                # Audit events are an ordinary-log projection. Raw source content remains
                # available through task artifacts, never through the event stream.
                from .redaction.projector import POLICY_VERSION, redact_value

                stored_payload, redaction_counts = redact_value(payload)
                if redaction_counts:
                    stored_payload = {
                        **stored_payload,
                        "_redaction": {
                            "policy_version": POLICY_VERSION,
                            "counts": redaction_counts,
                        },
                    }
            cursor.execute(
                "INSERT INTO task_event (task_id, event_type, actor_id, payload) VALUES (%s, %s, %s, %s)",
                (task_id, event_type, actor_id, json.dumps(stored_payload, ensure_ascii=False)),
            )

    def get_task_context(self, task_id: UUID) -> dict[str, Any]:
        with self.database.cursor() as cursor:
            row = cursor.execute(
                """
                SELECT title, task_type, status, sensitivity, created_by, policy, created_at
                FROM research_task WHERE id = %s
                """,
                (task_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"unknown task: {task_id}")
        return {
            "title": row[0],
            "task_type": row[1],
            "status": row[2],
            "sensitivity": row[3],
            "created_by": row[4],
            "policy": row[5],
            "created_at": row[6],
        }

    def list_task_contexts(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """Return recent task metadata without exposing artifacts or raw evidence."""

        with self.database.cursor() as cursor:
            rows = cursor.execute(
                """
                SELECT
                    task.id,
                    task.title,
                    task.task_type,
                    task.status,
                    task.sensitivity,
                    task.created_by,
                    task.policy,
                    task.created_at,
                    task.completed_at,
                    EXISTS (
                        SELECT 1
                        FROM artifact
                        WHERE artifact.task_id = task.id
                          AND artifact.artifact_kind = 'research_scope_card'
                    ) AS has_scope_card,
                    EXISTS (
                        SELECT 1
                        FROM artifact
                        WHERE artifact.task_id = task.id
                          AND artifact.artifact_kind = 'research_controller_report'
                    ) AS has_report
                FROM research_task AS task
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (max(1, min(limit, 100)),),
            ).fetchall()
        return [
            {
                "task_id": row[0],
                "title": row[1],
                "task_type": row[2],
                "status": row[3],
                "sensitivity": row[4],
                "created_by": row[5],
                "policy": row[6] or {},
                "created_at": row[7],
                "completed_at": row[8],
                "has_scope_card": bool(row[9]),
                "has_report": bool(row[10]),
            }
            for row in rows
        ]

    def list_recoverable_intakes(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """Return persisted intake jobs that have no scope card yet."""

        with self.database.cursor() as cursor:
            rows = cursor.execute(
                """
                SELECT task.id, task.title, task.status, task.sensitivity,
                       task.created_by, task.policy
                FROM research_task AS task
                WHERE task.task_type = 'question_driven_research'
                  AND task.status IN ('created', 'intake')
                  AND NOT EXISTS (
                      SELECT 1
                      FROM artifact
                      WHERE artifact.task_id = task.id
                        AND artifact.artifact_kind = 'research_scope_card'
                  )
                ORDER BY task.created_at
                LIMIT %s
                """,
                (max(1, min(limit, 1000)),),
            ).fetchall()
        return [
            {
                "task_id": row[0],
                "title": row[1],
                "status": row[2],
                "sensitivity": row[3],
                "created_by": row[4],
                "policy": row[5] or {},
            }
            for row in rows
        ]

    def latest_task_failure(self, task_id: UUID) -> dict[str, Any] | None:
        """Return the latest structured failure without exposing source content."""

        with self.database.cursor() as cursor:
            row = cursor.execute(
                """
                SELECT event_type, payload, created_at
                FROM task_event
                WHERE task_id = %s
                  AND (
                      event_type LIKE '%%.failed'
                      OR event_type LIKE '%%_failed'
                  )
                ORDER BY id DESC
                LIMIT 1
                """,
                (task_id,),
            ).fetchone()
        if row is None:
            return None
        payload = row[1] or {}
        return {
            "event_type": row[0],
            "error_code": payload.get("error_code"),
            "error_message": payload.get("error_message"),
            "created_at": row[2].isoformat(),
        }

    def add_task_member(
        self,
        *,
        task_id: UUID,
        principal_id: str,
        role: str,
        can_view_raw: bool,
    ) -> None:
        with self.database.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO task_member (task_id, principal_id, role, can_view_raw)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (task_id, principal_id) DO UPDATE SET
                    role = EXCLUDED.role,
                    can_view_raw = EXCLUDED.can_view_raw
                """,
                (task_id, principal_id, role, can_view_raw),
            )

    def get_task_member(self, *, task_id: UUID, principal_id: str) -> dict[str, Any] | None:
        with self.database.cursor() as cursor:
            row = cursor.execute(
                """
                SELECT role, can_view_raw FROM task_member
                WHERE task_id = %s AND principal_id = %s
                """,
                (task_id, principal_id),
            ).fetchone()
        return {"role": row[0], "can_view_raw": row[1]} if row else None

    def start_or_resume_workflow(
        self,
        *,
        task_id: UUID,
        workflow_id: str,
        spec_sha256: str,
    ) -> tuple[UUID, str]:
        with self.database.cursor() as cursor:
            row = cursor.execute(
                """
                INSERT INTO workflow_run (task_id, workflow_id, spec_sha256, status)
                VALUES (%s, %s, %s, 'running')
                ON CONFLICT (task_id, workflow_id, spec_sha256) DO UPDATE SET
                    status = CASE
                        WHEN workflow_run.status = 'completed' THEN 'completed'
                        ELSE 'running'
                    END,
                    updated_at = now()
                RETURNING id, status
                """,
                (task_id, workflow_id, spec_sha256),
            ).fetchone()
        return row[0], row[1]

    def begin_workflow_checkpoint(
        self,
        *,
        task_id: UUID,
        workflow_run_id: UUID,
        stage: str,
        idempotency_key: str,
        input_sha256: str,
    ) -> dict[str, Any]:
        with self.database.transaction():
            with self.database.cursor() as cursor:
                workflow = cursor.execute(
                    "SELECT 1 FROM workflow_run WHERE id = %s AND task_id = %s",
                    (workflow_run_id, task_id),
                ).fetchone()
                if workflow is None:
                    raise ValueError("workflow run must belong to task")
                row = cursor.execute(
                    """
                    SELECT id, idempotency_key, input_sha256, status, attempt_count,
                           output_artifact_ids, metrics, error_code
                    FROM workflow_checkpoint
                    WHERE workflow_run_id = %s AND stage = %s
                    FOR UPDATE
                    """,
                    (workflow_run_id, stage),
                ).fetchone()
                if row:
                    if row[1] != idempotency_key or row[2] != input_sha256:
                        raise ValueError("checkpoint input changed for existing workflow stage")
                    if row[3] == "completed":
                        return {
                            "checkpoint_id": row[0],
                            "status": row[3],
                            "attempt_count": row[4],
                            "output_artifact_ids": row[5],
                            "metrics": row[6],
                            "error_code": row[7],
                            "skip": True,
                        }
                    row = cursor.execute(
                        """
                        UPDATE workflow_checkpoint SET
                            status = 'running', attempt_count = attempt_count + 1,
                            error_code = NULL, started_at = now(), updated_at = now(),
                            completed_at = NULL
                        WHERE id = %s
                        RETURNING id, status, attempt_count, output_artifact_ids, metrics, error_code
                        """,
                        (row[0],),
                    ).fetchone()
                else:
                    row = cursor.execute(
                        """
                        INSERT INTO workflow_checkpoint (
                            task_id, workflow_run_id, stage, idempotency_key,
                            input_sha256, status
                        ) VALUES (%s, %s, %s, %s, %s, 'running')
                        RETURNING id, status, attempt_count, output_artifact_ids, metrics, error_code
                        """,
                        (task_id, workflow_run_id, stage, idempotency_key, input_sha256),
                    ).fetchone()
                cursor.execute(
                    """
                    UPDATE workflow_run SET current_stage = %s, status = 'running', updated_at = now()
                    WHERE id = %s AND task_id = %s
                    """,
                    (stage, workflow_run_id, task_id),
                )
        return {
            "checkpoint_id": row[0],
            "status": row[1],
            "attempt_count": row[2],
            "output_artifact_ids": row[3],
            "metrics": row[4],
            "error_code": row[5],
            "skip": False,
        }

    def finish_workflow_checkpoint(
        self,
        *,
        task_id: UUID,
        workflow_run_id: UUID,
        checkpoint_id: UUID,
        status: str,
        output_artifact_ids: list[UUID],
        metrics: dict[str, Any],
        error_code: str | None = None,
    ) -> None:
        with self.database.cursor() as cursor:
            invalid = cursor.execute(
                """
                SELECT count(*) FROM unnest(%s::uuid[]) AS requested(id)
                LEFT JOIN artifact ON artifact.id = requested.id AND artifact.task_id = %s
                WHERE artifact.id IS NULL
                """,
                (output_artifact_ids, task_id),
            ).fetchone()[0]
            if invalid:
                raise ValueError("checkpoint output artifacts must belong to task")
            updated = cursor.execute(
                """
                UPDATE workflow_checkpoint SET
                    status = %s, output_artifact_ids = %s, metrics = %s,
                    error_code = %s, updated_at = now(),
                    completed_at = CASE WHEN %s IN ('completed', 'failed') THEN now() ELSE NULL END
                WHERE id = %s AND task_id = %s AND workflow_run_id = %s
                RETURNING id
                """,
                (
                    status,
                    output_artifact_ids,
                    json.dumps(metrics, ensure_ascii=False),
                    error_code,
                    status,
                    checkpoint_id,
                    task_id,
                    workflow_run_id,
                ),
            ).fetchone()
            if updated is None:
                raise ValueError("checkpoint must belong to workflow and task")
            if status in {"interrupted", "failed"}:
                cursor.execute(
                    """
                    UPDATE workflow_run SET status = %s, updated_at = now()
                    WHERE id = %s AND task_id = %s
                    """,
                    (status, workflow_run_id, task_id),
                )

    def finish_workflow_run(
        self,
        *,
        task_id: UUID,
        workflow_run_id: UUID,
        status: str,
    ) -> None:
        with self.database.cursor() as cursor:
            updated = cursor.execute(
                """
                UPDATE workflow_run SET status = %s, updated_at = now(),
                    completed_at = CASE WHEN %s IN ('completed', 'failed') THEN now() ELSE NULL END
                WHERE id = %s AND task_id = %s
                RETURNING id
                """,
                (status, status, workflow_run_id, task_id),
            ).fetchone()
            if updated is None:
                raise ValueError("workflow run must belong to task")

    def start_operation_run(
        self,
        *,
        task_id: UUID,
        workflow_run_id: UUID | None,
        stage: str,
        component_type: str,
        component_name: str,
        operation: str,
        idempotency_key: str,
        input_artifact_ids: list[UUID] | None = None,
        items_in: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[UUID, int]:
        inputs = input_artifact_ids or []
        with self.database.transaction():
            with self.database.cursor() as cursor:
                invalid = cursor.execute(
                    """
                    SELECT count(*) FROM unnest(%s::uuid[]) AS requested(id)
                    LEFT JOIN artifact ON artifact.id = requested.id AND artifact.task_id = %s
                    WHERE artifact.id IS NULL
                    """,
                    (inputs, task_id),
                ).fetchone()[0]
                if invalid:
                    raise ValueError("operation input artifacts must belong to task")
                previous = cursor.execute(
                    """
                    SELECT id, attempt_no FROM operation_run
                    WHERE task_id = %s AND idempotency_key = %s
                    ORDER BY attempt_no DESC LIMIT 1
                    FOR UPDATE
                    """,
                    (task_id, idempotency_key),
                ).fetchone()
                attempt_no = previous[1] + 1 if previous else 1
                operation_run_id = cursor.execute(
                    """
                    INSERT INTO operation_run (
                        task_id, workflow_run_id, stage, component_type, component_name,
                        operation, idempotency_key, attempt_no, status, retry_of,
                        input_artifact_ids, items_in, metadata
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'running', %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        task_id,
                        workflow_run_id,
                        stage,
                        component_type,
                        component_name,
                        operation,
                        idempotency_key,
                        attempt_no,
                        previous[0] if previous else None,
                        inputs,
                        items_in,
                        json.dumps(metadata or {}, ensure_ascii=False),
                    ),
                ).fetchone()[0]
        return operation_run_id, attempt_no

    def finish_operation_run(
        self,
        *,
        task_id: UUID,
        operation_run_id: UUID,
        status: str,
        latency_ms: float,
        output_artifact_ids: list[UUID] | None = None,
        error_code: str | None = None,
        items_out: int | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        estimated_cost: float | None = None,
        cost_currency: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        outputs = output_artifact_ids or []
        with self.database.cursor() as cursor:
            invalid = cursor.execute(
                """
                SELECT count(*) FROM unnest(%s::uuid[]) AS requested(id)
                LEFT JOIN artifact ON artifact.id = requested.id AND artifact.task_id = %s
                WHERE artifact.id IS NULL
                """,
                (outputs, task_id),
            ).fetchone()[0]
            if invalid:
                raise ValueError("operation output artifacts must belong to task")
            updated = cursor.execute(
                """
                UPDATE operation_run SET
                    status = %s, completed_at = now(), latency_ms = %s,
                    error_code = %s, output_artifact_ids = %s, items_out = %s,
                    input_tokens = %s, output_tokens = %s, estimated_cost = %s,
                    cost_currency = %s, metadata = metadata || %s::jsonb
                WHERE id = %s AND task_id = %s
                RETURNING id
                """,
                (
                    status,
                    latency_ms,
                    error_code,
                    outputs,
                    items_out,
                    input_tokens,
                    output_tokens,
                    estimated_cost,
                    cost_currency,
                    json.dumps(metadata or {}, ensure_ascii=False),
                    operation_run_id,
                    task_id,
                ),
            ).fetchone()
            if updated is None:
                raise ValueError("operation run must belong to task")

    def observability_summary(self, *, task_id: UUID) -> dict[str, Any]:
        with self.database.cursor() as cursor:
            operation_rows = cursor.execute(
                """
                SELECT component_type, component_name, status, count(*),
                       coalesce(sum(latency_ms), 0),
                       coalesce(sum(estimated_cost), 0),
                       count(*) FILTER (WHERE attempt_no > 1),
                       count(*) FILTER (WHERE error_code IS NOT NULL)
                FROM operation_run WHERE task_id = %s
                GROUP BY component_type, component_name, status
                ORDER BY component_type, component_name, status
                """,
                (task_id,),
            ).fetchall()
            model_rows = cursor.execute(
                """
                SELECT provider, model, count(*),
                       count(*) FILTER (WHERE error_code IS NOT NULL),
                       coalesce(sum(latency_ms), 0),
                       coalesce(sum(input_tokens), 0),
                       coalesce(sum(output_tokens), 0),
                       coalesce(sum(estimated_cost), 0),
                       max(cost_currency)
                FROM model_run WHERE task_id = %s
                GROUP BY provider, model ORDER BY provider, model
                """,
                (task_id,),
            ).fetchall()
            checkpoint_rows = cursor.execute(
                """
                SELECT stage, status, attempt_count, output_artifact_ids, metrics, error_code
                FROM workflow_checkpoint WHERE task_id = %s ORDER BY started_at
                """,
                (task_id,),
            ).fetchall()
            invalid_model_inputs = cursor.execute(
                """
                SELECT count(*)
                FROM model_run
                CROSS JOIN LATERAL unnest(model_run.input_artifact_ids) AS input_id
                LEFT JOIN artifact ON artifact.id = input_id AND artifact.task_id = model_run.task_id
                WHERE model_run.task_id = %s AND artifact.id IS NULL
                """,
                (task_id,),
            ).fetchone()[0]
            incomplete_model_trace = cursor.execute(
                """
                SELECT count(*) FROM model_run
                WHERE task_id = %s AND (
                    provider = '' OR model = '' OR purpose = '' OR
                    prompt_template_sha256 IS NULL OR policy_decision IS NULL
                )
                """,
                (task_id,),
            ).fetchone()[0]
            incomplete_model_operation_trace = cursor.execute(
                """
                SELECT count(*) FROM operation_run
                WHERE task_id = %s AND component_type = 'model' AND (
                    cardinality(input_artifact_ids) = 0 OR
                    NOT (metadata ? 'governance_decision') OR
                    NOT (metadata ? 'model_version')
                )
                """,
                (task_id,),
            ).fetchone()[0]
        return {
            "task_id": str(task_id),
            "operations": [
                {
                    "component_type": row[0],
                    "component_name": row[1],
                    "status": row[2],
                    "calls": row[3],
                    "latency_ms": float(row[4]),
                    "estimated_cost": float(row[5]),
                    "retry_calls": row[6],
                    "error_calls": row[7],
                }
                for row in operation_rows
            ],
            "models": [
                {
                    "provider": row[0],
                    "model": row[1],
                    "calls": row[2],
                    "error_calls": row[3],
                    "latency_ms": float(row[4]),
                    "input_tokens": row[5],
                    "output_tokens": row[6],
                    "estimated_cost": float(row[7]),
                    "cost_currency": row[8],
                }
                for row in model_rows
            ],
            "checkpoints": [
                {
                    "stage": row[0],
                    "status": row[1],
                    "attempt_count": row[2],
                    "output_artifact_ids": [str(item) for item in row[3]],
                    "metrics": row[4],
                    "error_code": row[5],
                }
                for row in checkpoint_rows
            ],
            "model_trace_complete": (
                invalid_model_inputs == 0
                and incomplete_model_trace == 0
                and incomplete_model_operation_trace == 0
            ),
            "invalid_model_input_artifact_count": invalid_model_inputs,
            "incomplete_model_trace_count": incomplete_model_trace,
            "incomplete_model_operation_trace_count": incomplete_model_operation_trace,
        }

    def list_artifact_catalog(self, task_id: UUID) -> list[dict[str, Any]]:
        """Return task-local metadata only; artifact bytes remain in immutable storage."""

        with self.database.cursor() as cursor:
            rows = cursor.execute(
                """
                SELECT id, artifact_kind, object_key, sha256, content_type,
                       byte_length, source_url, parent_artifact_id, created_at
                FROM artifact
                WHERE task_id = %s
                ORDER BY created_at, id
                """,
                (task_id,),
            ).fetchall()
        return [
            {
                "artifact_id": str(row[0]),
                "artifact_kind": row[1],
                "object_key": row[2],
                "sha256": row[3],
                "content_type": row[4],
                "byte_length": row[5],
                "source_url": row[6],
                "parent_artifact_id": str(row[7]) if row[7] else None,
                "created_at": row[8].isoformat(),
            }
            for row in rows
        ]

    def register_task_dataset(
        self,
        *,
        task_id: UUID,
        logical_name: str,
        dataset_kind: str,
        schema_definition: dict[str, Any],
        records: list[dict[str, Any]],
        source_artifact_ids: list[UUID],
        data_artifact_id: UUID,
        content_sha256: str,
        quality_summary: dict[str, Any],
        status: str = "ready",
        version: int = 1,
    ) -> tuple[UUID, int]:
        """Register one immutable dataset version and its queryable JSONB records.

        Identical materializations reuse the latest version.  Changed content
        always creates a new version and retains the previous records. Repeated
        upstream record keys are losslessly and deterministically disambiguated.
        """

        prepared_records, collision_count = _prepare_dataset_records(records)
        persisted_quality_summary = dict(quality_summary)
        persisted_quality_summary["record_key_collision_count"] = collision_count
        persisted_quality_summary["stored_unique_record_key_count"] = len(
            prepared_records
        )
        with self.database.transaction():
            with self.database.cursor() as cursor:
                # Serialize first materialization too. ``FOR UPDATE`` on the
                # latest dataset cannot lock a row that does not exist yet.
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"{task_id}:{logical_name}",),
                )
                latest = cursor.execute(
                    """
                    SELECT id, version, content_sha256
                    FROM task_dataset
                    WHERE task_id = %s AND logical_name = %s
                    ORDER BY version DESC
                    LIMIT 1
                    FOR UPDATE
                    """,
                    (task_id, logical_name),
                ).fetchone()
                if latest is not None and latest[2] == content_sha256:
                    return latest[0], latest[1]
                actual_version = max(
                    version,
                    (latest[1] + 1) if latest is not None else 1,
                )
                dataset_id = cursor.execute(
                    """
                    INSERT INTO task_dataset (
                        task_id, logical_name, dataset_kind, version,
                        schema_definition, row_count, source_artifact_ids,
                        data_artifact_id, content_sha256, status, quality_summary
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        task_id,
                        logical_name,
                        dataset_kind,
                        actual_version,
                        json.dumps(schema_definition, ensure_ascii=False),
                        len(records),
                        source_artifact_ids,
                        data_artifact_id,
                        content_sha256,
                        status,
                        json.dumps(persisted_quality_summary, ensure_ascii=False),
                    ),
                ).fetchone()[0]
                if latest is not None:
                    cursor.execute(
                        """
                        UPDATE task_dataset
                        SET status = 'superseded'
                        WHERE task_id = %s AND id = %s
                        """,
                        (task_id, latest[0]),
                    )
                for item in prepared_records:
                    record_key = item["record_key"]
                    record = item.get("record", item)
                    provenance = item.get("provenance", {})
                    quality = item.get("quality", {})
                    canonical = json.dumps(
                        record, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                    )
                    cursor.execute(
                        """
                        INSERT INTO task_data_record (
                            task_id, dataset_id, record_key, record,
                            provenance, quality, content_sha256
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            task_id,
                            dataset_id,
                            record_key,
                            json.dumps(record, ensure_ascii=False),
                            json.dumps(provenance, ensure_ascii=False),
                            json.dumps(quality, ensure_ascii=False),
                            hashlib.sha256(canonical.encode()).hexdigest(),
                        ),
                    )
        return dataset_id, actual_version

    def get_task_data_catalog(self, task_id: UUID) -> list[dict[str, Any]]:
        with self.database.cursor() as cursor:
            rows = cursor.execute(
                """
                SELECT id, logical_name, dataset_kind, version, schema_definition,
                       row_count, source_artifact_ids, data_artifact_id,
                       content_sha256, status, quality_summary, created_at
                FROM task_dataset
                WHERE task_id = %s
                ORDER BY logical_name, version
                """,
                (task_id,),
            ).fetchall()
        return [
            {
                "dataset_id": str(row[0]),
                "logical_name": row[1],
                "dataset_kind": row[2],
                "version": row[3],
                "schema_definition": row[4],
                "row_count": row[5],
                "source_artifact_ids": [str(value) for value in row[6]],
                "data_artifact_id": str(row[7]) if row[7] else None,
                "content_sha256": row[8],
                "status": row[9],
                "quality_summary": row[10],
                "created_at": row[11].isoformat(),
            }
            for row in rows
        ]

    def query_task_dataset_records(
        self,
        *,
        task_id: UUID,
        logical_name: str,
        version: int | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Read a bounded page from one task-local logical dataset."""

        with self.database.cursor() as cursor:
            if version is None:
                dataset = cursor.execute(
                    """
                    SELECT id, version, dataset_kind, row_count, status,
                           schema_definition, quality_summary
                    FROM task_dataset
                    WHERE task_id = %s AND logical_name = %s
                    ORDER BY version DESC
                    LIMIT 1
                    """,
                    (task_id, logical_name),
                ).fetchone()
            else:
                dataset = cursor.execute(
                    """
                    SELECT id, version, dataset_kind, row_count, status,
                           schema_definition, quality_summary
                    FROM task_dataset
                    WHERE task_id = %s AND logical_name = %s AND version = %s
                    """,
                    (task_id, logical_name, version),
                ).fetchone()
            if dataset is None:
                raise LookupError("task dataset not found")
            rows = cursor.execute(
                """
                SELECT record_key, record, provenance, quality,
                       content_sha256, created_at
                FROM task_data_record
                WHERE task_id = %s AND dataset_id = %s
                ORDER BY id
                LIMIT %s OFFSET %s
                """,
                (task_id, dataset[0], limit, offset),
            ).fetchall()
        return {
            "dataset_id": str(dataset[0]),
            "logical_name": logical_name,
            "version": dataset[1],
            "dataset_kind": dataset[2],
            "row_count": dataset[3],
            "status": dataset[4],
            "schema_definition": dataset[5],
            "quality_summary": dataset[6],
            "limit": limit,
            "offset": offset,
            "records": [
                {
                    "record_key": row[0],
                    "record": row[1],
                    "provenance": row[2],
                    "quality": row[3],
                    "content_sha256": row[4],
                    "created_at": row[5].isoformat(),
                }
                for row in rows
            ],
        }

    def get_task_analysis(self, task_id: UUID) -> dict[str, Any]:
        with self.database.cursor() as cursor:
            plans = cursor.execute(
                """
                SELECT id, version, question, data_profile, plan, planner_kind,
                       planner_provider, planner_model, input_artifact_id,
                       output_artifact_id, status, created_at, completed_at
                FROM task_analysis_plan
                WHERE task_id = %s
                ORDER BY version
                """,
                (task_id,),
            ).fetchall()
            runs = cursor.execute(
                """
                SELECT id, plan_id, step_id, method, status, input_dataset_ids,
                       result_artifact_id, result_summary, quality_checks,
                       error_code, started_at, completed_at
                FROM task_analysis_run
                WHERE task_id = %s
                ORDER BY started_at, step_id
                """,
                (task_id,),
            ).fetchall()
        return {
            "plans": [
                {
                    "plan_id": str(row[0]),
                    "version": row[1],
                    "question": row[2],
                    "data_profile": row[3],
                    "plan": row[4],
                    "planner_kind": row[5],
                    "planner_provider": row[6],
                    "planner_model": row[7],
                    "input_artifact_id": str(row[8]) if row[8] else None,
                    "output_artifact_id": str(row[9]) if row[9] else None,
                    "status": row[10],
                    "created_at": row[11].isoformat(),
                    "completed_at": row[12].isoformat() if row[12] else None,
                }
                for row in plans
            ],
            "runs": [
                {
                    "run_id": str(row[0]),
                    "plan_id": str(row[1]),
                    "step_id": row[2],
                    "method": row[3],
                    "status": row[4],
                    "input_dataset_ids": [str(value) for value in row[5]],
                    "result_artifact_id": str(row[6]) if row[6] else None,
                    "result_summary": row[7],
                    "quality_checks": row[8],
                    "error_code": row[9],
                    "started_at": row[10].isoformat(),
                    "completed_at": row[11].isoformat() if row[11] else None,
                }
                for row in runs
            ],
        }

    def task_workspace_capabilities(self, task_id: UUID) -> dict[str, bool]:
        """Return cheap existence flags for the live task projection."""

        with self.database.cursor() as cursor:
            row = cursor.execute(
                """
                SELECT
                    EXISTS (
                        SELECT 1 FROM task_dataset WHERE task_id = %s
                    ),
                    EXISTS (
                        SELECT 1 FROM task_analysis_plan WHERE task_id = %s
                    )
                """,
                (task_id, task_id),
            ).fetchone()
        return {
            "has_task_data": bool(row[0]),
            "has_analysis": bool(row[1]),
        }

    def save_task_analysis_plan(
        self,
        *,
        task_id: UUID,
        question: str,
        data_profile: dict[str, Any],
        plan: dict[str, Any],
        planner_kind: str,
        planner_provider: str | None,
        planner_model: str | None,
        input_artifact_id: UUID,
        output_artifact_id: UUID,
    ) -> UUID:
        with self.database.transaction():
            with self.database.cursor() as cursor:
                cursor.execute(
                    "SELECT id FROM research_task WHERE id = %s FOR UPDATE",
                    (task_id,),
                ).fetchone()
                latest = cursor.execute(
                    """
                    SELECT COALESCE(max(version), 0)
                    FROM task_analysis_plan
                    WHERE task_id = %s
                    """,
                    (task_id,),
                ).fetchone()
                version = int(latest[0]) + 1
                return cursor.execute(
                    """
                    INSERT INTO task_analysis_plan (
                        task_id, version, question, data_profile, plan, planner_kind,
                        planner_provider, planner_model, input_artifact_id,
                        output_artifact_id, status
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'planned')
                    RETURNING id
                    """,
                    (
                        task_id,
                        version,
                        question,
                        json.dumps(data_profile, ensure_ascii=False),
                        json.dumps(plan, ensure_ascii=False),
                        planner_kind,
                        planner_provider,
                        planner_model,
                        input_artifact_id,
                        output_artifact_id,
                    ),
                ).fetchone()[0]

    def save_task_analysis_run(
        self,
        *,
        task_id: UUID,
        plan_id: UUID,
        step_id: str,
        method: str,
        status: str,
        input_dataset_ids: list[UUID],
        result_artifact_id: UUID | None,
        result_summary: dict[str, Any],
        quality_checks: dict[str, Any],
        error_code: str | None = None,
    ) -> UUID:
        with self.database.cursor() as cursor:
            return cursor.execute(
                """
                INSERT INTO task_analysis_run (
                    task_id, plan_id, step_id, method, status,
                    input_dataset_ids, result_artifact_id, result_summary,
                    quality_checks, error_code, completed_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (task_id, plan_id, step_id) DO UPDATE SET
                    method = EXCLUDED.method,
                    status = EXCLUDED.status,
                    input_dataset_ids = EXCLUDED.input_dataset_ids,
                    result_artifact_id = EXCLUDED.result_artifact_id,
                    result_summary = EXCLUDED.result_summary,
                    quality_checks = EXCLUDED.quality_checks,
                    error_code = EXCLUDED.error_code,
                    completed_at = now()
                RETURNING id
                """,
                (
                    task_id,
                    plan_id,
                    step_id,
                    method,
                    status,
                    input_dataset_ids,
                    result_artifact_id,
                    json.dumps(result_summary, ensure_ascii=False),
                    json.dumps(quality_checks, ensure_ascii=False),
                    error_code,
                ),
            ).fetchone()[0]

    def finish_task_analysis_plan(
        self, *, task_id: UUID, plan_id: UUID, status: str
    ) -> None:
        with self.database.cursor() as cursor:
            updated = cursor.execute(
                """
                UPDATE task_analysis_plan
                SET status = %s, completed_at = now()
                WHERE task_id = %s AND id = %s
                RETURNING id
                """,
                (status, task_id, plan_id),
            ).fetchone()
        if updated is None:
            raise KeyError("analysis plan does not belong to task")

    def save_artifact(
        self,
        *,
        task_id: UUID,
        artifact_kind: str,
        filename: str,
        data: bytes,
        content_type: str,
        sensitivity: str,
        source_url: str | None = None,
        parent_artifact_id: UUID | None = None,
        access_policy: dict[str, Any] | None = None,
    ) -> tuple[UUID, str, str]:
        digest = hashlib.sha256(data).hexdigest()
        with self.database.cursor() as cursor:
            existing = cursor.execute(
                "SELECT id, object_key FROM artifact WHERE task_id = %s AND sha256 = %s AND artifact_kind = %s",
                (task_id, digest, artifact_kind),
            ).fetchone()
        if existing:
            return existing[0], existing[1], digest

        artifact_id = uuid4()
        object_key = artifact_object_key(task_id, artifact_id, filename)
        self.objects.put_object(
            self.bucket,
            object_key,
            BytesIO(data),
            length=len(data),
            content_type=content_type,
        )
        try:
            with self.database.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO artifact (
                        id, task_id, artifact_kind, object_key, sha256, content_type,
                        byte_length, sensitivity, source_url, parent_artifact_id, access_policy
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        artifact_id,
                        task_id,
                        artifact_kind,
                        object_key,
                        digest,
                        content_type,
                        len(data),
                        sensitivity,
                        source_url,
                        parent_artifact_id,
                        json.dumps(access_policy or {}, ensure_ascii=False),
                    ),
                )
        except Exception:
            self.objects.remove_object(self.bucket, object_key)
            raise
        return artifact_id, object_key, digest

    def save_json(
        self,
        *,
        task_id: UUID,
        artifact_kind: str,
        filename: str,
        value: Any,
        sensitivity: str,
        source_url: str | None = None,
        parent_artifact_id: UUID | None = None,
        access_policy: dict[str, Any] | None = None,
    ) -> tuple[UUID, str, str]:
        data = (json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n").encode("utf-8")
        return self.save_artifact(
            task_id=task_id,
            artifact_kind=artifact_kind,
            filename=filename,
            data=data,
            content_type="application/json",
            sensitivity=sensitivity,
            source_url=source_url,
            parent_artifact_id=parent_artifact_id,
            access_policy=access_policy,
        )

    def load_json_artifacts(self, task_id: UUID, artifact_kind: str) -> list[Any]:
        with self.database.cursor() as cursor:
            rows = cursor.execute(
                "SELECT object_key FROM artifact WHERE task_id = %s AND artifact_kind = %s ORDER BY created_at",
                (task_id, artifact_kind),
            ).fetchall()
        values: list[Any] = []
        for (object_key,) in rows:
            response = self.objects.get_object(self.bucket, object_key)
            try:
                values.append(json.loads(response.read()))
            finally:
                response.close()
                response.release_conn()
        return values

    def artifact_kind_count(self, *, task_id: UUID, artifact_kind: str) -> int:
        with self.database.cursor() as cursor:
            return cursor.execute(
                "SELECT count(*) FROM artifact WHERE task_id = %s AND artifact_kind = %s",
                (task_id, artifact_kind),
            ).fetchone()[0]

    def load_artifact_bytes(self, task_id: UUID, artifact_id: UUID) -> bytes:
        with self.database.cursor() as cursor:
            row = cursor.execute(
                "SELECT object_key FROM artifact WHERE task_id = %s AND id = %s",
                (task_id, artifact_id),
            ).fetchone()
        if row is None:
            raise KeyError(f"artifact does not belong to task: {artifact_id}")
        response = self.objects.get_object(self.bucket, row[0])
        try:
            return response.read()
        finally:
            response.close()
            response.release_conn()

    def get_artifact_metadata(self, *, task_id: UUID, artifact_id: UUID) -> dict[str, Any]:
        with self.database.cursor() as cursor:
            row = cursor.execute(
                """
                SELECT artifact_kind, object_key, sha256, content_type, byte_length,
                       sensitivity, source_url, parent_artifact_id, access_policy
                FROM artifact WHERE task_id = %s AND id = %s
                """,
                (task_id, artifact_id),
            ).fetchone()
        if row is None:
            raise KeyError(f"artifact does not belong to task: {artifact_id}")
        return {
            "artifact_kind": row[0],
            "object_key": row[1],
            "sha256": row[2],
            "content_type": row[3],
            "byte_length": row[4],
            "sensitivity": row[5],
            "source_url": row[6],
            "parent_artifact_id": row[7],
            "access_policy": row[8],
        }

    def find_redaction_projection(
        self,
        *,
        task_id: UUID,
        source_artifact_id: UUID,
        policy_version: str,
        audience: str,
    ) -> UUID | None:
        with self.database.cursor() as cursor:
            row = cursor.execute(
                """
                SELECT projected_artifact_id FROM redaction_projection
                WHERE task_id = %s AND source_artifact_id = %s
                  AND policy_version = %s AND audience = %s
                """,
                (task_id, source_artifact_id, policy_version, audience),
            ).fetchone()
        return row[0] if row else None

    def record_redaction_projection(
        self,
        *,
        task_id: UUID,
        source_artifact_id: UUID,
        projected_artifact_id: UUID,
        policy_version: str,
        audience: str,
        rules_sha256: str,
        source_sha256: str,
        projected_sha256: str,
        redaction_counts: dict[str, int],
        generator_version: str,
    ) -> UUID:
        with self.database.cursor() as cursor:
            valid = cursor.execute(
                """
                SELECT count(*) FROM artifact
                WHERE task_id = %s AND id IN (%s, %s)
                """,
                (task_id, source_artifact_id, projected_artifact_id),
            ).fetchone()[0]
            expected = 1 if source_artifact_id == projected_artifact_id else 2
            if valid != expected:
                raise ValueError("redaction source and projection must belong to task")
            row = cursor.execute(
                """
                INSERT INTO redaction_projection (
                    task_id, source_artifact_id, projected_artifact_id,
                    policy_version, audience, rules_sha256, source_sha256,
                    projected_sha256, redaction_counts, generator_version
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (task_id, source_artifact_id, policy_version, audience)
                    DO NOTHING
                RETURNING id
                """,
                (
                    task_id,
                    source_artifact_id,
                    projected_artifact_id,
                    policy_version,
                    audience,
                    rules_sha256,
                    source_sha256,
                    projected_sha256,
                    json.dumps(redaction_counts, ensure_ascii=False),
                    generator_version,
                ),
            ).fetchone()
            if row:
                return row[0]
            return cursor.execute(
                """
                SELECT id FROM redaction_projection
                WHERE task_id = %s AND source_artifact_id = %s
                  AND policy_version = %s AND audience = %s
                """,
                (task_id, source_artifact_id, policy_version, audience),
            ).fetchone()[0]

    def add_evidence_span(
        self,
        *,
        task_id: UUID,
        artifact_id: UUID,
        exact_quote: str,
        locator: dict[str, Any],
        sensitivity: str | None = None,
        access_policy: dict[str, Any] | None = None,
    ) -> UUID:
        quote_sha256 = hashlib.sha256(exact_quote.encode("utf-8")).hexdigest()
        with self.database.cursor() as cursor:
            artifact = cursor.execute(
                "SELECT sensitivity FROM artifact WHERE task_id = %s AND id = %s",
                (task_id, artifact_id),
            ).fetchone()
            if artifact is None:
                raise ValueError(f"artifact does not belong to task: {artifact_id}")
            existing = cursor.execute(
                """
                SELECT id FROM evidence_span
                WHERE task_id = %s AND artifact_id = %s AND quote_sha256 = %s AND locator = %s
                """,
                (task_id, artifact_id, quote_sha256, json.dumps(locator, ensure_ascii=False)),
            ).fetchone()
            if existing:
                return existing[0]
            inserted = cursor.execute(
                """
                INSERT INTO evidence_span (
                    task_id, artifact_id, exact_quote, quote_sha256, locator,
                    sensitivity, access_policy
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    task_id,
                    artifact_id,
                    exact_quote,
                    quote_sha256,
                    json.dumps(locator, ensure_ascii=False),
                    sensitivity or artifact[0],
                    json.dumps(access_policy or {}, ensure_ascii=False),
                ),
            ).fetchone()[0]
            return inserted

    def add_claim(
        self,
        *,
        task_id: UUID,
        external_id: str,
        statement: str,
        status: str,
        confidence: float,
        reasoning: str,
        qualifiers: list[str],
        sensitivity: str | None = None,
        access_policy: dict[str, Any] | None = None,
    ) -> UUID:
        with self.database.cursor() as cursor:
            task_sensitivity = cursor.execute(
                "SELECT sensitivity FROM research_task WHERE id = %s", (task_id,)
            ).fetchone()
            if task_sensitivity is None:
                raise KeyError(f"unknown task: {task_id}")
            existing = cursor.execute(
                "SELECT id FROM claim WHERE task_id = %s AND external_id = %s",
                (task_id, external_id),
            ).fetchone()
            if existing:
                return existing[0]
            return cursor.execute(
                """
                INSERT INTO claim (
                    task_id, external_id, statement, status, confidence, reasoning,
                    qualifiers, sensitivity, access_policy
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    task_id,
                    external_id,
                    statement,
                    status,
                    confidence,
                    reasoning,
                    json.dumps(qualifiers, ensure_ascii=False),
                    sensitivity or task_sensitivity[0],
                    json.dumps(access_policy or {}, ensure_ascii=False),
                ),
            ).fetchone()[0]

    def upsert_claim(
        self,
        *,
        task_id: UUID,
        external_id: str,
        statement: str,
        status: str,
        confidence: float,
        reasoning: str,
        qualifiers: list[str],
        sensitivity: str | None = None,
        access_policy: dict[str, Any] | None = None,
    ) -> UUID:
        with self.database.cursor() as cursor:
            task_sensitivity = cursor.execute(
                "SELECT sensitivity FROM research_task WHERE id = %s", (task_id,)
            ).fetchone()
            if task_sensitivity is None:
                raise KeyError(f"unknown task: {task_id}")
            return cursor.execute(
                """
                INSERT INTO claim (
                    task_id, external_id, statement, status, confidence, reasoning,
                    qualifiers, sensitivity, access_policy
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (task_id, external_id) DO UPDATE SET
                    statement = EXCLUDED.statement,
                    status = EXCLUDED.status,
                    confidence = EXCLUDED.confidence,
                    reasoning = EXCLUDED.reasoning,
                    qualifiers = EXCLUDED.qualifiers,
                    sensitivity = EXCLUDED.sensitivity,
                    access_policy = EXCLUDED.access_policy
                RETURNING id
                """,
                (
                    task_id,
                    external_id,
                    statement,
                    status,
                    confidence,
                    reasoning,
                    json.dumps(qualifiers, ensure_ascii=False),
                    sensitivity or task_sensitivity[0],
                    json.dumps(access_policy or {}, ensure_ascii=False),
                ),
            ).fetchone()[0]

    def link_claim_evidence(self, claim_id: UUID, evidence_span_id: UUID, relation: str) -> None:
        with self.database.cursor() as cursor:
            task_match = cursor.execute(
                """
                SELECT claim.task_id = evidence_span.task_id
                FROM claim, evidence_span
                WHERE claim.id = %s AND evidence_span.id = %s
                """,
                (claim_id, evidence_span_id),
            ).fetchone()
            if task_match is None:
                raise KeyError("claim or evidence span does not exist")
            if not task_match[0]:
                raise ValueError("claim and evidence span belong to different tasks")
            cursor.execute(
                """
                INSERT INTO claim_evidence (claim_id, evidence_span_id, relation)
                VALUES (%s, %s, %s)
                ON CONFLICT DO NOTHING
                """,
                (claim_id, evidence_span_id, relation),
            )

    def start_model_run(
        self,
        *,
        task_id: UUID,
        provider: str,
        model: str,
        purpose: str,
        prompt_template_sha256: str,
        input_artifact_ids: list[UUID],
        raw_sensitive_data_sent: bool,
        policy_decision: dict[str, Any],
        request_metadata: dict[str, Any] | None = None,
    ) -> UUID:
        with self.database.cursor() as cursor:
            invalid = cursor.execute(
                """
                SELECT count(*)
                FROM unnest(%s::uuid[]) AS requested(id)
                LEFT JOIN artifact ON artifact.id = requested.id AND artifact.task_id = %s
                WHERE artifact.id IS NULL
                """,
                (input_artifact_ids, task_id),
            ).fetchone()[0]
            if invalid:
                raise ValueError("model input artifacts must belong to the task")
            return cursor.execute(
                """
                INSERT INTO model_run (
                    task_id, provider, model, purpose, prompt_template_sha256,
                    input_artifact_ids, raw_sensitive_data_sent, policy_decision,
                    request_metadata
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    task_id,
                    provider,
                    model,
                    purpose,
                    prompt_template_sha256,
                    input_artifact_ids,
                    raw_sensitive_data_sent,
                    json.dumps(policy_decision, ensure_ascii=False),
                    json.dumps(request_metadata or {}, ensure_ascii=False),
                ),
            ).fetchone()[0]

    def finish_model_run(
        self,
        *,
        task_id: UUID,
        model_run_id: UUID,
        output_artifact_id: UUID | None,
        latency_ms: float | None,
        input_tokens: int | None,
        prompt_cache_hit_tokens: int | None,
        prompt_cache_miss_tokens: int | None,
        output_tokens: int | None,
        total_tokens: int | None,
        estimated_cost: float | None,
        cost_currency: str | None,
        cost_basis: str | None,
        error_code: str | None = None,
    ) -> None:
        with self.database.cursor() as cursor:
            if output_artifact_id is not None:
                valid = cursor.execute(
                    "SELECT 1 FROM artifact WHERE task_id = %s AND id = %s",
                    (task_id, output_artifact_id),
                ).fetchone()
                if valid is None:
                    raise ValueError("model output artifact must belong to the task")
            updated = cursor.execute(
                """
                UPDATE model_run SET
                    output_artifact_id = %s,
                    latency_ms = %s,
                    input_tokens = %s,
                    prompt_cache_hit_tokens = %s,
                    prompt_cache_miss_tokens = %s,
                    output_tokens = %s,
                    total_tokens = %s,
                    estimated_cost = %s,
                    cost_currency = %s,
                    cost_basis = %s,
                    completed_at = now(),
                    error_code = %s
                WHERE id = %s AND task_id = %s
                RETURNING id
                """,
                (
                    output_artifact_id,
                    latency_ms,
                    input_tokens,
                    prompt_cache_hit_tokens,
                    prompt_cache_miss_tokens,
                    output_tokens,
                    total_tokens,
                    estimated_cost,
                    cost_currency,
                    cost_basis,
                    error_code,
                    model_run_id,
                    task_id,
                ),
            ).fetchone()
            if updated is None:
                raise KeyError(f"model run does not belong to task: {model_run_id}")

    def upsert_claim_candidate(
        self,
        *,
        task_id: UUID,
        model_run_id: UUID,
        candidate: Any,
        gate_status: str,
        validation: dict[str, Any],
    ) -> UUID:
        with self.database.cursor() as cursor:
            model_run = cursor.execute(
                """
                SELECT research_task.sensitivity
                FROM model_run
                JOIN research_task ON research_task.id = model_run.task_id
                WHERE model_run.id = %s AND model_run.task_id = %s
                """,
                (model_run_id, task_id),
            ).fetchone()
            if model_run is None:
                raise ValueError("model run must belong to candidate task")
            return cursor.execute(
                """
                INSERT INTO claim_candidate (
                    task_id, external_id, model_run_id, statement,
                    source_language_statement, claim_type, subject, temporal_scope,
                    numeric_value, unit, billing_basis, qualifiers, materiality,
                    model_confidence, status, gate_status, validation,
                    sensitivity, access_policy
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'proposed', %s, %s, %s, %s)
                ON CONFLICT (task_id, external_id) DO UPDATE SET
                    model_run_id = EXCLUDED.model_run_id,
                    statement = EXCLUDED.statement,
                    source_language_statement = EXCLUDED.source_language_statement,
                    claim_type = EXCLUDED.claim_type,
                    subject = EXCLUDED.subject,
                    temporal_scope = EXCLUDED.temporal_scope,
                    numeric_value = EXCLUDED.numeric_value,
                    unit = EXCLUDED.unit,
                    billing_basis = EXCLUDED.billing_basis,
                    qualifiers = EXCLUDED.qualifiers,
                    materiality = EXCLUDED.materiality,
                    model_confidence = EXCLUDED.model_confidence,
                    status = 'proposed',
                    gate_status = EXCLUDED.gate_status,
                    validation = EXCLUDED.validation,
                    sensitivity = EXCLUDED.sensitivity,
                    access_policy = EXCLUDED.access_policy,
                    updated_at = now()
                RETURNING id
                """,
                (
                    task_id,
                    candidate.external_id,
                    model_run_id,
                    candidate.statement,
                    candidate.source_language_statement,
                    candidate.claim_type.value,
                    candidate.subject,
                    candidate.temporal_scope,
                    candidate.numeric_value,
                    candidate.unit,
                    candidate.billing_basis,
                    json.dumps(candidate.qualifiers, ensure_ascii=False),
                    candidate.materiality,
                    candidate.model_confidence,
                    gate_status,
                    json.dumps(validation, ensure_ascii=False),
                    model_run[0],
                    json.dumps({}, ensure_ascii=False),
                ),
            ).fetchone()[0]

    def link_candidate_evidence(
        self,
        *,
        task_id: UUID,
        candidate_id: UUID,
        evidence_span_id: UUID,
        relation: str,
    ) -> None:
        with self.database.cursor() as cursor:
            valid = cursor.execute(
                """
                SELECT 1
                FROM claim_candidate, evidence_span
                WHERE claim_candidate.id = %s AND claim_candidate.task_id = %s
                  AND evidence_span.id = %s AND evidence_span.task_id = %s
                """,
                (candidate_id, task_id, evidence_span_id, task_id),
            ).fetchone()
            if valid is None:
                raise ValueError("candidate and evidence span must belong to the task")
            cursor.execute(
                """
                INSERT INTO claim_candidate_evidence (candidate_id, evidence_span_id, relation)
                VALUES (%s, %s, %s)
                ON CONFLICT DO NOTHING
                """,
                (candidate_id, evidence_span_id, relation),
            )

    def get_claim_candidate_id(self, *, task_id: UUID, external_id: str) -> UUID:
        with self.database.cursor() as cursor:
            row = cursor.execute(
                "SELECT id FROM claim_candidate WHERE task_id = %s AND external_id = %s",
                (task_id, external_id),
            ).fetchone()
        if row is None:
            raise KeyError(f"unknown candidate in task: {external_id}")
        return row[0]

    def get_claim_candidate_current_revision(
        self, *, task_id: UUID, candidate_id: UUID
    ) -> tuple[UUID, int] | None:
        with self.database.cursor() as cursor:
            row = cursor.execute(
                """
                SELECT revision.id, revision.revision_no
                FROM claim_candidate
                JOIN claim_candidate_revision AS revision
                  ON revision.id = claim_candidate.current_revision_id
                WHERE claim_candidate.id = %s AND claim_candidate.task_id = %s
                  AND revision.candidate_id = claim_candidate.id
                """,
                (candidate_id, task_id),
            ).fetchone()
        return (row[0], row[1]) if row else None

    def append_claim_candidate_revision(
        self,
        *,
        task_id: UUID,
        candidate_id: UUID,
        parent_revision_id: UUID | None,
        source_kind: str,
        actor_id: str,
        model_run_id: UUID | None,
        candidate_payload: dict[str, Any],
        change_reason: str,
    ) -> tuple[UUID, int, bool, str]:
        canonical = json.dumps(
            candidate_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        content_sha256 = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        with self.database.transaction():
            with self.database.cursor() as cursor:
                candidate = cursor.execute(
                    "SELECT 1 FROM claim_candidate WHERE id = %s AND task_id = %s FOR UPDATE",
                    (candidate_id, task_id),
                ).fetchone()
                if candidate is None:
                    raise ValueError("candidate must belong to revision task")
                if parent_revision_id is not None:
                    parent = cursor.execute(
                        """
                        SELECT 1 FROM claim_candidate_revision
                        WHERE id = %s AND task_id = %s AND candidate_id = %s
                        """,
                        (parent_revision_id, task_id, candidate_id),
                    ).fetchone()
                    if parent is None:
                        raise ValueError("parent revision must belong to candidate and task")
                if model_run_id is not None:
                    model_run = cursor.execute(
                        "SELECT 1 FROM model_run WHERE id = %s AND task_id = %s",
                        (model_run_id, task_id),
                    ).fetchone()
                    if model_run is None:
                        raise ValueError("revision model run must belong to task")
                existing = cursor.execute(
                    """
                    SELECT id, revision_no FROM claim_candidate_revision
                    WHERE candidate_id = %s AND content_sha256 = %s
                    """,
                    (candidate_id, content_sha256),
                ).fetchone()
                if existing:
                    return existing[0], existing[1], False, content_sha256
                revision_no = cursor.execute(
                    """
                    SELECT coalesce(max(revision_no), 0) + 1
                    FROM claim_candidate_revision WHERE candidate_id = %s
                    """,
                    (candidate_id,),
                ).fetchone()[0]
                revision_id = cursor.execute(
                    """
                    INSERT INTO claim_candidate_revision (
                        task_id, candidate_id, revision_no, parent_revision_id,
                        source_kind, actor_id, model_run_id, candidate_payload,
                        content_sha256, change_reason
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        task_id,
                        candidate_id,
                        revision_no,
                        parent_revision_id,
                        source_kind,
                        actor_id,
                        model_run_id,
                        json.dumps(candidate_payload, ensure_ascii=False),
                        content_sha256,
                        change_reason,
                    ),
                ).fetchone()[0]
        return revision_id, revision_no, True, content_sha256

    def record_claim_candidate_validation(
        self,
        *,
        task_id: UUID,
        candidate_id: UUID,
        revision_id: UUID,
        gate_algorithm_version: str,
        gate_status: str,
        validation: dict[str, Any],
        actor_id: str,
    ) -> UUID:
        canonical = json.dumps(validation, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        validation_sha256 = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        with self.database.cursor() as cursor:
            valid = cursor.execute(
                """
                SELECT 1 FROM claim_candidate_revision
                WHERE id = %s AND task_id = %s AND candidate_id = %s
                """,
                (revision_id, task_id, candidate_id),
            ).fetchone()
            if valid is None:
                raise ValueError("validation revision must belong to candidate and task")
            inserted = cursor.execute(
                """
                INSERT INTO claim_candidate_validation_run (
                    task_id, candidate_id, revision_id, gate_algorithm_version,
                    gate_status, validation, validation_sha256, actor_id
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (revision_id, gate_algorithm_version, validation_sha256)
                    DO NOTHING
                RETURNING id
                """,
                (
                    task_id,
                    candidate_id,
                    revision_id,
                    gate_algorithm_version,
                    gate_status,
                    json.dumps(validation, ensure_ascii=False),
                    validation_sha256,
                    actor_id,
                ),
            ).fetchone()
            if inserted:
                return inserted[0]
            return cursor.execute(
                """
                SELECT id FROM claim_candidate_validation_run
                WHERE revision_id = %s AND gate_algorithm_version = %s
                  AND validation_sha256 = %s
                """,
                (revision_id, gate_algorithm_version, validation_sha256),
            ).fetchone()[0]

    def set_claim_candidate_current_revision(
        self,
        *,
        task_id: UUID,
        candidate_id: UUID,
        revision_id: UUID,
    ) -> None:
        with self.database.cursor() as cursor:
            updated = cursor.execute(
                """
                UPDATE claim_candidate SET current_revision_id = %s, updated_at = now()
                WHERE id = %s AND task_id = %s
                  AND EXISTS (
                    SELECT 1 FROM claim_candidate_revision
                    WHERE id = %s AND task_id = %s AND candidate_id = %s
                  )
                RETURNING id
                """,
                (revision_id, candidate_id, task_id, revision_id, task_id, candidate_id),
            ).fetchone()
            if updated is None:
                raise ValueError("current revision must belong to candidate and task")

    def record_claim_repair_attempt(
        self,
        *,
        repair_spec_id: str,
        task_id: UUID,
        candidate_id: UUID,
        from_revision_id: UUID,
        to_revision_id: UUID,
        actor_id: str,
        method: str,
        status: str,
        failure_reasons_before: list[str],
        proposed_changes: dict[str, Any],
        field_diff: dict[str, Any],
        rationale: str,
        result_gate_status: str,
        validation_after: dict[str, Any],
    ) -> UUID:
        with self.database.cursor() as cursor:
            revisions = cursor.execute(
                """
                SELECT count(*) FROM claim_candidate_revision
                WHERE id IN (%s, %s) AND task_id = %s AND candidate_id = %s
                """,
                (from_revision_id, to_revision_id, task_id, candidate_id),
            ).fetchone()[0]
            expected = 1 if from_revision_id == to_revision_id else 2
            if revisions != expected:
                raise ValueError("repair revisions must belong to candidate and task")
            inserted = cursor.execute(
                """
                INSERT INTO claim_repair_attempt (
                    repair_spec_id, task_id, candidate_id, from_revision_id, to_revision_id,
                    actor_id, method, status, failure_reasons_before,
                    proposed_changes, field_diff, rationale, result_gate_status,
                    validation_after
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (task_id, repair_spec_id) DO NOTHING
                RETURNING id
                """,
                (
                    repair_spec_id,
                    task_id,
                    candidate_id,
                    from_revision_id,
                    to_revision_id,
                    actor_id,
                    method,
                    status,
                    json.dumps(failure_reasons_before, ensure_ascii=False),
                    json.dumps(proposed_changes, ensure_ascii=False),
                    json.dumps(field_diff, ensure_ascii=False),
                    rationale,
                    result_gate_status,
                    json.dumps(validation_after, ensure_ascii=False),
                ),
            ).fetchone()
            if inserted:
                return inserted[0]
            return cursor.execute(
                "SELECT id FROM claim_repair_attempt WHERE task_id = %s AND repair_spec_id = %s",
                (task_id, repair_spec_id),
            ).fetchone()[0]

    def claim_candidate_revision_history(
        self, *, task_id: UUID, candidate_id: UUID
    ) -> list[dict[str, Any]]:
        with self.database.cursor() as cursor:
            rows = cursor.execute(
                """
                SELECT id, revision_no, parent_revision_id, source_kind, actor_id,
                       model_run_id, candidate_payload, content_sha256, change_reason, created_at
                FROM claim_candidate_revision
                WHERE task_id = %s AND candidate_id = %s
                ORDER BY revision_no
                """,
                (task_id, candidate_id),
            ).fetchall()
        return [
            {
                "revision_id": str(row[0]),
                "revision_no": row[1],
                "parent_revision_id": str(row[2]) if row[2] else None,
                "source_kind": row[3],
                "actor_id": row[4],
                "model_run_id": str(row[5]) if row[5] else None,
                "candidate_payload": row[6],
                "content_sha256": row[7],
                "change_reason": row[8],
                "created_at": row[9].isoformat(),
            }
            for row in rows
        ]

    def persist_claim_candidate_version(
        self,
        *,
        task_id: UUID,
        model_run_id: UUID,
        candidate: Any,
        gate_status: str,
        validation: dict[str, Any],
        gate_algorithm_version: str,
        source_kind: str,
        actor_id: str,
        change_reason: str,
    ) -> tuple[UUID, UUID, int, UUID, bool]:
        """Append content and validation, updating the current projection only for a new revision."""

        try:
            candidate_id = self.get_claim_candidate_id(
                task_id=task_id, external_id=candidate.external_id
            )
        except KeyError:
            candidate_id = self.upsert_claim_candidate(
                task_id=task_id,
                model_run_id=model_run_id,
                candidate=candidate,
                gate_status=gate_status,
                validation=validation,
            )
        current = self.get_claim_candidate_current_revision(
            task_id=task_id, candidate_id=candidate_id
        )
        revision_id, revision_no, created, _ = self.append_claim_candidate_revision(
            task_id=task_id,
            candidate_id=candidate_id,
            parent_revision_id=current[0] if current else None,
            source_kind=source_kind,
            actor_id=actor_id,
            model_run_id=model_run_id,
            candidate_payload=candidate.model_dump(mode="json"),
            change_reason=change_reason,
        )
        validation_id = self.record_claim_candidate_validation(
            task_id=task_id,
            candidate_id=candidate_id,
            revision_id=revision_id,
            gate_algorithm_version=gate_algorithm_version,
            gate_status=gate_status,
            validation=validation,
            actor_id="deterministic-claim-gates",
        )
        became_current = current is None or created
        if became_current:
            self.upsert_claim_candidate(
                task_id=task_id,
                model_run_id=model_run_id,
                candidate=candidate,
                gate_status=gate_status,
                validation=validation,
            )
            self.set_claim_candidate_current_revision(
                task_id=task_id,
                candidate_id=candidate_id,
                revision_id=revision_id,
            )
        return candidate_id, revision_id, revision_no, validation_id, became_current

    def upsert_counterevidence_query(
        self,
        *,
        task_id: UUID,
        query: "CounterevidenceQuery",
        spec_hash: str,
    ) -> UUID:
        with self.database.cursor() as cursor:
            return cursor.execute(
                """
                INSERT INTO counterevidence_query (
                    task_id, external_id, claim_external_ids, dimension, strategy,
                    query_text, language, freshness, include_domains, exclude_domains, spec_hash
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (task_id, external_id) DO UPDATE SET
                    claim_external_ids = EXCLUDED.claim_external_ids,
                    dimension = EXCLUDED.dimension,
                    strategy = EXCLUDED.strategy,
                    query_text = EXCLUDED.query_text,
                    language = EXCLUDED.language,
                    freshness = EXCLUDED.freshness,
                    include_domains = EXCLUDED.include_domains,
                    exclude_domains = EXCLUDED.exclude_domains,
                    spec_hash = EXCLUDED.spec_hash
                RETURNING id
                """,
                (
                    task_id,
                    query.id,
                    query.claim_ids,
                    query.dimension.value,
                    query.strategy.value,
                    query.text,
                    query.language,
                    query.freshness,
                    query.include_domains,
                    query.exclude_domains,
                    spec_hash,
                ),
            ).fetchone()[0]

    def record_counterevidence_attempt(
        self,
        *,
        task_id: UUID,
        query_id: UUID,
        attempt: "CounterevidenceAttempt",
        result_artifact_id: UUID | None,
    ) -> UUID:
        with self.database.cursor() as cursor:
            return cursor.execute(
                """
                INSERT INTO counterevidence_attempt (
                    task_id, query_id, provider, attempt_no, status, started_at, finished_at,
                    request_id, elapsed_ms, candidate_count, unique_domain_count,
                    unique_cluster_count, error_code, estimated_cost, result_artifact_id
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (query_id, provider, attempt_no) DO UPDATE SET
                    status = EXCLUDED.status,
                    started_at = EXCLUDED.started_at,
                    finished_at = EXCLUDED.finished_at,
                    request_id = EXCLUDED.request_id,
                    elapsed_ms = EXCLUDED.elapsed_ms,
                    candidate_count = EXCLUDED.candidate_count,
                    unique_domain_count = EXCLUDED.unique_domain_count,
                    unique_cluster_count = EXCLUDED.unique_cluster_count,
                    error_code = EXCLUDED.error_code,
                    estimated_cost = EXCLUDED.estimated_cost,
                    result_artifact_id = EXCLUDED.result_artifact_id
                RETURNING id
                """,
                (
                    task_id,
                    query_id,
                    attempt.provider,
                    attempt.attempt_no,
                    attempt.status.value,
                    attempt.started_at,
                    attempt.finished_at,
                    attempt.request_id,
                    attempt.elapsed_ms,
                    attempt.candidate_count,
                    attempt.unique_domain_count,
                    attempt.unique_cluster_count,
                    attempt.error_code,
                    attempt.estimated_cost,
                    result_artifact_id,
                ),
            ).fetchone()[0]

    def upsert_claim_research_state(
        self,
        *,
        task_id: UUID,
        target: "ClaimResearchTarget",
        coverage_artifact_id: UUID | None = None,
    ) -> UUID:
        with self.database.cursor() as cursor:
            claim = cursor.execute(
                "SELECT id FROM claim WHERE task_id = %s AND external_id = %s",
                (task_id, target.claim_external_id),
            ).fetchone()
            if claim is None:
                raise KeyError(f"claim does not exist in task: {target.claim_external_id}")
            return cursor.execute(
                """
                INSERT INTO claim_research_state (
                    task_id, claim_id, claim_external_id, dimension, materiality,
                    verification_level, counterevidence_status, last_coverage_artifact_id
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (task_id, claim_id) DO UPDATE SET
                    claim_external_id = EXCLUDED.claim_external_id,
                    dimension = EXCLUDED.dimension,
                    materiality = EXCLUDED.materiality,
                    verification_level = EXCLUDED.verification_level,
                    counterevidence_status = EXCLUDED.counterevidence_status,
                    last_coverage_artifact_id = COALESCE(
                        EXCLUDED.last_coverage_artifact_id,
                        claim_research_state.last_coverage_artifact_id
                    ),
                    updated_at = now()
                RETURNING claim_id
                """,
                (
                    task_id,
                    claim[0],
                    target.claim_external_id,
                    target.dimension.value,
                    target.materiality,
                    target.verification_level.value,
                    target.counterevidence_status.value,
                    coverage_artifact_id,
                ),
            ).fetchone()[0]

    def upsert_evidence_gap(self, *, task_id: UUID, gap: "EvidenceGap") -> UUID:
        with self.database.cursor() as cursor:
            return cursor.execute(
                """
                INSERT INTO evidence_gap (
                    task_id, external_id, claim_external_ids, dimension, gap_type,
                    description, source_url, access_status, next_action, status
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (task_id, external_id) DO UPDATE SET
                    claim_external_ids = EXCLUDED.claim_external_ids,
                    dimension = EXCLUDED.dimension,
                    gap_type = EXCLUDED.gap_type,
                    description = EXCLUDED.description,
                    source_url = EXCLUDED.source_url,
                    access_status = EXCLUDED.access_status,
                    next_action = EXCLUDED.next_action,
                    status = EXCLUDED.status,
                    updated_at = now()
                RETURNING id
                """,
                (
                    task_id,
                    gap.id,
                    gap.claim_ids,
                    gap.dimension.value,
                    gap.gap_type.value,
                    gap.description,
                    gap.source_url,
                    gap.access_status,
                    gap.next_action,
                    gap.status.value,
                ),
            ).fetchone()[0]

    def upsert_conflict(
        self,
        *,
        task_id: UUID,
        topic: str,
        status: str,
        resolution: str | None = None,
    ) -> UUID:
        with self.database.cursor() as cursor:
            return cursor.execute(
                """
                INSERT INTO conflict (task_id, topic, status, resolution)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (task_id, topic) DO UPDATE SET
                    status = EXCLUDED.status,
                    resolution = EXCLUDED.resolution
                RETURNING id
                """,
                (task_id, topic, status, resolution),
            ).fetchone()[0]

    def upsert_conflict_member(self, *, task_id: UUID, conflict_id: UUID, claim_id: UUID, position: str) -> None:
        with self.database.cursor() as cursor:
            valid = cursor.execute(
                """
                SELECT 1
                FROM conflict JOIN claim ON claim.id = %s
                WHERE conflict.id = %s AND conflict.task_id = %s AND claim.task_id = %s
                """,
                (claim_id, conflict_id, task_id, task_id),
            ).fetchone()
            if valid is None:
                raise ValueError("conflict and claim must belong to the requested task")
            cursor.execute(
                """
                INSERT INTO conflict_member (conflict_id, claim_id, position)
                VALUES (%s, %s, %s)
                ON CONFLICT (conflict_id, claim_id) DO UPDATE SET position = EXCLUDED.position
                """,
                (conflict_id, claim_id, position),
            )

    def upsert_source_document(self, document: "SourceDocument") -> UUID:
        assessment = document.assessment
        with self.database.cursor() as cursor:
            return cursor.execute(
                """
                INSERT INTO source_document (
                    id, task_id, artifact_id, original_url, normalized_url, registrable_domain,
                    title, publisher, author, published_at, updated_at, access_status,
                    content_sha256, normalized_text_sha256, simhash64, minhash_signature,
                    source_type, evidence_directness, independence, publisher_relationship,
                    timeliness, conflict_risk, classification_method, classification_confidence,
                    classification_reasons, review_status, needs_review, discovery_metadata
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s
                )
                ON CONFLICT (task_id, normalized_url) DO UPDATE SET
                    artifact_id = COALESCE(EXCLUDED.artifact_id, source_document.artifact_id),
                    original_url = EXCLUDED.original_url,
                    title = CASE WHEN EXCLUDED.title <> '' THEN EXCLUDED.title ELSE source_document.title END,
                    publisher = COALESCE(EXCLUDED.publisher, source_document.publisher),
                    author = COALESCE(EXCLUDED.author, source_document.author),
                    published_at = COALESCE(EXCLUDED.published_at, source_document.published_at),
                    updated_at = COALESCE(EXCLUDED.updated_at, source_document.updated_at),
                    access_status = EXCLUDED.access_status,
                    content_sha256 = COALESCE(EXCLUDED.content_sha256, source_document.content_sha256),
                    normalized_text_sha256 = COALESCE(
                        EXCLUDED.normalized_text_sha256, source_document.normalized_text_sha256
                    ),
                    simhash64 = COALESCE(EXCLUDED.simhash64, source_document.simhash64),
                    minhash_signature = COALESCE(EXCLUDED.minhash_signature, source_document.minhash_signature),
                    source_type = EXCLUDED.source_type,
                    evidence_directness = EXCLUDED.evidence_directness,
                    independence = EXCLUDED.independence,
                    publisher_relationship = EXCLUDED.publisher_relationship,
                    timeliness = EXCLUDED.timeliness,
                    conflict_risk = EXCLUDED.conflict_risk,
                    classification_method = EXCLUDED.classification_method,
                    classification_confidence = EXCLUDED.classification_confidence,
                    classification_reasons = EXCLUDED.classification_reasons,
                    review_status = EXCLUDED.review_status,
                    needs_review = EXCLUDED.needs_review,
                    discovery_metadata = EXCLUDED.discovery_metadata,
                    updated_record_at = now()
                RETURNING id
                """,
                (
                    document.id,
                    document.task_id,
                    document.artifact_id,
                    document.original_url,
                    document.normalized_url,
                    document.registrable_domain,
                    document.title,
                    document.publisher,
                    document.author,
                    document.published_at,
                    document.updated_at,
                    document.access_status.value,
                    document.content_sha256,
                    document.normalized_text_sha256,
                    document.simhash64,
                    json.dumps(document.minhash_signature) if document.minhash_signature is not None else None,
                    assessment.source_type.value,
                    assessment.evidence_directness.value,
                    assessment.independence.value,
                    assessment.publisher_relationship.value,
                    assessment.timeliness.value,
                    assessment.conflict_risk.value,
                    assessment.classification_method.value,
                    assessment.classification_confidence,
                    json.dumps(assessment.reasons, ensure_ascii=False),
                    assessment.review_status.value,
                    assessment.needs_review,
                    json.dumps(document.discovery_metadata, ensure_ascii=False),
                ),
            ).fetchone()[0]

    def upsert_source_cluster(
        self,
        *,
        task_id: UUID,
        cluster_kind: str,
        cluster_key: str,
        representative_source_id: UUID,
        metadata: dict[str, Any],
    ) -> UUID:
        with self.database.cursor() as cursor:
            return cursor.execute(
                """
                INSERT INTO source_cluster (
                    task_id, cluster_kind, cluster_key, representative_source_id, metadata
                ) VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (task_id, cluster_kind, cluster_key) DO UPDATE SET
                    representative_source_id = EXCLUDED.representative_source_id,
                    metadata = EXCLUDED.metadata
                RETURNING id
                """,
                (
                    task_id,
                    cluster_kind,
                    cluster_key,
                    representative_source_id,
                    json.dumps(metadata, ensure_ascii=False),
                ),
            ).fetchone()[0]

    def upsert_source_cluster_member(
        self,
        *,
        task_id: UUID,
        cluster_id: UUID,
        source_document_id: UUID,
        member_role: str,
        confidence: float,
        reasons: list[str],
    ) -> None:
        with self.database.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO source_cluster_member (
                    task_id, cluster_id, source_document_id, member_role, confidence, reasons
                ) VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (cluster_id, source_document_id) DO UPDATE SET
                    member_role = EXCLUDED.member_role,
                    confidence = EXCLUDED.confidence,
                    reasons = EXCLUDED.reasons
                """,
                (
                    task_id,
                    cluster_id,
                    source_document_id,
                    member_role,
                    confidence,
                    json.dumps(reasons, ensure_ascii=False),
                ),
            )

    def add_source_relation(
        self,
        *,
        task_id: UUID,
        from_source_id: UUID,
        to_source_id: UUID,
        relation_type: str,
        confidence: float,
        method: str,
        reasons: list[str],
        review_status: str,
    ) -> UUID:
        with self.database.cursor() as cursor:
            return cursor.execute(
                """
                INSERT INTO source_relation (
                    task_id, from_source_id, to_source_id, relation_type,
                    confidence, method, reasons, review_status
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (task_id, from_source_id, to_source_id, relation_type) DO UPDATE SET
                    confidence = EXCLUDED.confidence,
                    method = EXCLUDED.method,
                    reasons = EXCLUDED.reasons,
                    review_status = EXCLUDED.review_status
                RETURNING id
                """,
                (
                    task_id,
                    from_source_id,
                    to_source_id,
                    relation_type,
                    confidence,
                    method,
                    json.dumps(reasons, ensure_ascii=False),
                    review_status,
                ),
            ).fetchone()[0]

    def source_quality_counts(self, task_id: UUID) -> dict[str, int]:
        with self.database.cursor() as cursor:
            page_count = cursor.execute(
                "SELECT count(*) FROM source_document WHERE task_id = %s", (task_id,)
            ).fetchone()[0]
            independent_cluster_count = cursor.execute(
                "SELECT count(*) FROM source_cluster WHERE task_id = %s AND cluster_kind = 'independence'",
                (task_id,),
            ).fetchone()[0]
            review_count = cursor.execute(
                "SELECT count(*) FROM source_document WHERE task_id = %s AND needs_review", (task_id,)
            ).fetchone()[0]
        return {
            "source_page_count": page_count,
            "independent_source_cluster_count": independent_cluster_count,
            "needs_review_count": review_count,
        }
