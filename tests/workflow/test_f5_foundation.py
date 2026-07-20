from uuid import uuid4

import pytest

from trusted_researcher.redaction.projector import redact_text, redact_value, rules_sha256
from trusted_researcher.workflow import CheckpointedWorkflow, StageResult, WorkflowStage


def test_workflow_stages_have_required_order() -> None:
    assert [stage.value for stage in WorkflowStage] == [
        "planning",
        "discovery",
        "acquisition",
        "parsing",
        "source_assessment",
        "claim_generation",
        "counterevidence",
        "validation",
        "report",
    ]


def test_workflow_rejects_missing_executor_before_database_work() -> None:
    with pytest.raises(ValueError, match="missing stages"):
        CheckpointedWorkflow(
            store=object(),  # type: ignore[arg-type]
            task_id=uuid4(),
            workflow_id="fixture",
            spec_payload={},
            executors={},
        )


def test_stage_result_rejects_non_governed_status() -> None:
    with pytest.raises(ValueError):
        StageResult(operation_status="failed")


def test_redactor_covers_every_f5_sensitive_pattern_without_echoing_values() -> None:
    source = (
        "email=alice.synthetic@example.test; phone=+86 13800138000; "
        "token=sk-SYNTHETIC-ONLY-000000000000; id=11010519491231002X; "
        "PRIVATE_CODE_ID=OMEGA_INTERNAL_42"
    )
    projected, counts = redact_text(source)
    assert set(counts) == {
        "email",
        "phone",
        "token",
        "identity_document",
        "private_code_identifier",
    }
    assert "alice.synthetic@example.test" not in projected
    assert "13800138000" not in projected
    assert "SYNTHETIC-ONLY" not in projected
    assert "11010519491231002X" not in projected
    assert "OMEGA_INTERNAL_42" not in projected


def test_json_redaction_preserves_shape_and_has_stable_rules_hash() -> None:
    projected, counts = redact_value(
        {"contact": ["alice.synthetic@example.test", "+86 13800138000"], "enabled": True}
    )
    assert projected == {
        "contact": ["[REDACTED:EMAIL]", "[REDACTED:PHONE]"],
        "enabled": True,
    }
    assert counts == {"email": 1, "phone": 1}
    assert len(rules_sha256()) == 64
