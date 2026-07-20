import pytest

from trusted_researcher.governance import (
    AccessPurpose,
    ContentAccessRequest,
    ModelAccessRequest,
    ModelDeployment,
    Sensitivity,
    decide_content_access,
    decide_model_access,
)


def test_public_content_can_use_remote_model() -> None:
    decision = decide_model_access(
        ModelAccessRequest(
            sensitivity=Sensitivity.PUBLIC,
            deployment=ModelDeployment.REMOTE_SHARED,
            sends_raw_content=True,
        )
    )
    assert decision.allowed


@pytest.mark.parametrize("sensitivity", [Sensitivity.INTERNAL, Sensitivity.CONFIDENTIAL])
def test_sensitive_raw_content_cannot_use_shared_remote_model(sensitivity: Sensitivity) -> None:
    decision = decide_model_access(
        ModelAccessRequest(
            sensitivity=sensitivity,
            deployment=ModelDeployment.REMOTE_SHARED,
            sends_raw_content=True,
            task_owner_authorized=True,
        )
    )
    assert not decision.allowed
    assert decision.reason_code == "sensitive_raw_remote_forbidden"


def test_minimized_sensitive_content_requires_owner_authorization() -> None:
    decision = decide_model_access(
        ModelAccessRequest(
            sensitivity=Sensitivity.CONFIDENTIAL,
            deployment=ModelDeployment.REMOTE_SHARED,
            sends_raw_content=False,
            data_minimized=True,
        )
    )
    assert not decision.allowed


def test_restricted_content_never_uses_remote_endpoint() -> None:
    decision = decide_model_access(
        ModelAccessRequest(
            sensitivity=Sensitivity.RESTRICTED,
            deployment=ModelDeployment.APPROVED_PRIVATE,
            sends_raw_content=False,
            endpoint_approved=True,
            task_owner_authorized=True,
            data_minimized=True,
        )
    )
    assert not decision.allowed


def test_local_model_can_process_restricted_raw_content() -> None:
    decision = decide_model_access(
        ModelAccessRequest(
            sensitivity=Sensitivity.RESTRICTED,
            deployment=ModelDeployment.LOCAL,
            sends_raw_content=True,
        )
    )
    assert decision.allowed


def test_approved_private_endpoint_still_requires_raw_authorization() -> None:
    decision = decide_model_access(
        ModelAccessRequest(
            sensitivity=Sensitivity.CONFIDENTIAL,
            deployment=ModelDeployment.APPROVED_PRIVATE,
            sends_raw_content=True,
            endpoint_approved=True,
        )
    )
    assert not decision.allowed


def test_sensitive_raw_analysis_requires_privileged_task_member() -> None:
    decision = decide_content_access(
        ContentAccessRequest(
            sensitivity=Sensitivity.CONFIDENTIAL,
            purpose=AccessPurpose.ANALYSIS,
            member_role="viewer",
            can_view_raw=False,
            raw_requested=True,
        )
    )
    assert not decision.allowed
    assert decision.reason_code == "raw_analysis_not_authorized"


@pytest.mark.parametrize(
    "purpose", [AccessPurpose.DISPLAY, AccessPurpose.EXPORT, AccessPurpose.LOG]
)
def test_sensitive_ordinary_outputs_require_projection(purpose: AccessPurpose) -> None:
    decision = decide_content_access(
        ContentAccessRequest(
            sensitivity=Sensitivity.CONFIDENTIAL,
            purpose=purpose,
            member_role="analyst",
            can_view_raw=True,
            raw_requested=False,
        )
    )
    assert decision.allowed
    assert decision.use_projection
    assert not decision.raw_allowed
