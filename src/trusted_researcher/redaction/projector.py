"""Deterministic redaction projections that never overwrite source artifacts."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from time import perf_counter
from typing import Any
from uuid import UUID

from ..governance import (
    AccessPurpose,
    ContentAccessRequest,
    Sensitivity,
    decide_content_access,
)
from ..task_store import TaskStore


POLICY_VERSION = "synthetic-sensitive-redaction-v0.1.0"
GENERATOR_VERSION = "deterministic-redactor-v0.1.0"


@dataclass(frozen=True, slots=True)
class RedactionRule:
    name: str
    pattern: re.Pattern[str]
    replacement: str


RULES = (
    RedactionRule(
        "private_code_identifier",
        re.compile(r"(?i)(?:PRIVATE_CODE_ID|INTERNAL_CODE_ID)\s*[:=]\s*[A-Z0-9_.:-]+"),
        "[REDACTED:PRIVATE_CODE_ID]",
    ),
    RedactionRule(
        "token",
        re.compile(
            r"(?i)(?:\b(?:sk|BSAT)-[A-Z0-9_-]{12,}\b|"
            r"(?:api[_-]?key|access[_-]?token|secret)\s*[:=]\s*[^\s,;\"']+)"
        ),
        "[REDACTED:TOKEN]",
    ),
    RedactionRule(
        "email",
        re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b"),
        "[REDACTED:EMAIL]",
    ),
    RedactionRule(
        "phone",
        re.compile(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)"),
        "[REDACTED:PHONE]",
    ),
    RedactionRule(
        "identity_document",
        re.compile(r"(?<!\d)\d{17}[0-9Xx](?!\d)"),
        "[REDACTED:IDENTITY_DOCUMENT]",
    ),
)


def rules_sha256() -> str:
    value = [
        {"name": rule.name, "pattern": rule.pattern.pattern, "replacement": rule.replacement}
        for rule in RULES
    ]
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def redact_text(value: str) -> tuple[str, dict[str, int]]:
    redacted = value
    counts: dict[str, int] = {}
    for rule in RULES:
        redacted, count = rule.pattern.subn(rule.replacement, redacted)
        if count:
            counts[rule.name] = count
    return redacted, counts


def redact_value(value: Any) -> tuple[Any, dict[str, int]]:
    counts: dict[str, int] = {}

    def merge(items: dict[str, int]) -> None:
        for name, count in items.items():
            counts[name] = counts.get(name, 0) + count

    if isinstance(value, str):
        redacted, local = redact_text(value)
        merge(local)
        return redacted, counts
    if isinstance(value, list):
        output = []
        for item in value:
            projected, local = redact_value(item)
            output.append(projected)
            merge(local)
        return output, counts
    if isinstance(value, dict):
        output = {}
        for key, item in value.items():
            projected, local = redact_value(item)
            output[key] = projected
            merge(local)
        return output, counts
    return value, counts


class ArtifactAccessService:
    def __init__(self, store: TaskStore) -> None:
        self.store = store

    def _project(
        self,
        *,
        task_id: UUID,
        source_artifact_id: UUID,
        audience: str,
    ) -> UUID:
        existing = self.store.find_redaction_projection(
            task_id=task_id,
            source_artifact_id=source_artifact_id,
            policy_version=POLICY_VERSION,
            audience=audience,
        )
        if existing:
            return existing
        metadata = self.store.get_artifact_metadata(
            task_id=task_id, artifact_id=source_artifact_id
        )
        raw = self.store.load_artifact_bytes(task_id, source_artifact_id)
        content_type = metadata["content_type"] or "application/octet-stream"
        if content_type == "application/json":
            value = json.loads(raw)
            projected_value, counts = redact_value(value)
            projected = (
                json.dumps(projected_value, ensure_ascii=False, indent=2) + "\n"
            ).encode("utf-8")
        elif content_type.startswith("text/"):
            projected_text, counts = redact_text(raw.decode("utf-8"))
            projected = projected_text.encode("utf-8")
        else:
            raise ValueError("binary artifact requires a type-specific redaction projector")
        projected_id, _, projected_sha256 = self.store.save_artifact(
            task_id=task_id,
            artifact_kind="redacted_projection",
            filename=f"projection-{source_artifact_id}-{audience}.json"
            if content_type == "application/json"
            else f"projection-{source_artifact_id}-{audience}.txt",
            data=projected,
            content_type=content_type,
            sensitivity="internal",
            parent_artifact_id=source_artifact_id,
            access_policy={
                "audience": audience,
                "source_artifact_id": str(source_artifact_id),
                "policy_version": POLICY_VERSION,
            },
        )
        self.store.record_redaction_projection(
            task_id=task_id,
            source_artifact_id=source_artifact_id,
            projected_artifact_id=projected_id,
            policy_version=POLICY_VERSION,
            audience=audience,
            rules_sha256=rules_sha256(),
            source_sha256=metadata["sha256"],
            projected_sha256=projected_sha256,
            redaction_counts=counts,
            generator_version=GENERATOR_VERSION,
        )
        self.store.append_event(
            task_id,
            "artifact.redaction_projection_created",
            "deterministic-redactor",
            {
                "source_artifact_id": str(source_artifact_id),
                "projected_artifact_id": str(projected_id),
                "audience": audience,
                "policy_version": POLICY_VERSION,
                "redaction_counts": counts,
            },
        )
        return projected_id

    def read(
        self,
        *,
        task_id: UUID,
        artifact_id: UUID,
        principal_id: str,
        purpose: AccessPurpose,
        raw_requested: bool,
    ) -> dict[str, Any]:
        metadata = self.store.get_artifact_metadata(task_id=task_id, artifact_id=artifact_id)
        member = self.store.get_task_member(task_id=task_id, principal_id=principal_id)
        decision = decide_content_access(
            ContentAccessRequest(
                sensitivity=Sensitivity(metadata["sensitivity"]),
                purpose=purpose,
                member_role=member["role"] if member else None,
                can_view_raw=member["can_view_raw"] if member else False,
                raw_requested=raw_requested,
            )
        )
        self.store.append_event(
            task_id,
            "artifact.access_decided",
            principal_id,
            {
                "artifact_id": str(artifact_id),
                "purpose": purpose.value,
                "raw_requested": raw_requested,
                "allowed": decision.allowed,
                "raw_allowed": decision.raw_allowed,
                "use_projection": decision.use_projection,
                "reason_code": decision.reason_code,
            },
        )
        if not decision.allowed:
            raise PermissionError(decision.reason_code)
        selected_id = artifact_id
        if decision.use_projection:
            operation_id, _ = self.store.start_operation_run(
                task_id=task_id,
                workflow_run_id=None,
                stage="redaction",
                component_type="redaction",
                component_name=GENERATOR_VERSION,
                operation=f"project_for_{purpose.value}",
                idempotency_key=(
                    f"redaction:{artifact_id}:{POLICY_VERSION}:{purpose.value}:{principal_id}"
                ),
                input_artifact_ids=[artifact_id],
            )
            started = perf_counter()
            selected_id = self._project(
                task_id=task_id,
                source_artifact_id=artifact_id,
                audience=purpose.value,
            )
            self.store.finish_operation_run(
                task_id=task_id,
                operation_run_id=operation_id,
                status="succeeded",
                latency_ms=(perf_counter() - started) * 1000,
                output_artifact_ids=[selected_id],
                items_out=1,
                metadata={"policy_version": POLICY_VERSION},
            )
        return {
            "content": self.store.load_artifact_bytes(task_id, selected_id),
            "selected_artifact_id": selected_id,
            "source_artifact_id": artifact_id,
            "decision": decision.model_dump(mode="json"),
        }
