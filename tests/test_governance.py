import pytest

from trusted_researcher.governance import (
    ModelAccessRequest,
    ModelDeployment,
    Sensitivity,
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
