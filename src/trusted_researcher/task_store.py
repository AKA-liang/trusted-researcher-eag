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
            cursor.execute(
                "INSERT INTO task_event (task_id, event_type, actor_id, payload) VALUES (%s, %s, %s, %s)",
                (task_id, event_type, actor_id, json.dumps(payload, ensure_ascii=False)),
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
                        byte_length, sensitivity, source_url, parent_artifact_id
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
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

    def add_evidence_span(
        self,
        *,
        task_id: UUID,
        artifact_id: UUID,
        exact_quote: str,
        locator: dict[str, Any],
    ) -> UUID:
        quote_sha256 = hashlib.sha256(exact_quote.encode("utf-8")).hexdigest()
        with self.database.cursor() as cursor:
            artifact = cursor.execute(
                "SELECT 1 FROM artifact WHERE task_id = %s AND id = %s",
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
                INSERT INTO evidence_span (task_id, artifact_id, exact_quote, quote_sha256, locator)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING id
                """,
                (task_id, artifact_id, exact_quote, quote_sha256, json.dumps(locator, ensure_ascii=False)),
            ).fetchone()[0]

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
    ) -> UUID:
        with self.database.cursor() as cursor:
            existing = cursor.execute(
                "SELECT id FROM claim WHERE task_id = %s AND external_id = %s",
                (task_id, external_id),
            ).fetchone()
            if existing:
                return existing[0]
            return cursor.execute(
                """
                INSERT INTO claim (task_id, external_id, statement, status, confidence, reasoning, qualifiers)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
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
    ) -> UUID:
        with self.database.cursor() as cursor:
            return cursor.execute(
                """
                INSERT INTO claim (task_id, external_id, statement, status, confidence, reasoning, qualifiers)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (task_id, external_id) DO UPDATE SET
                    statement = EXCLUDED.statement,
                    status = EXCLUDED.status,
                    confidence = EXCLUDED.confidence,
                    reasoning = EXCLUDED.reasoning,
                    qualifiers = EXCLUDED.qualifiers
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
                "SELECT 1 FROM model_run WHERE id = %s AND task_id = %s",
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
                    model_confidence, status, gate_status, validation
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'proposed', %s, %s)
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
