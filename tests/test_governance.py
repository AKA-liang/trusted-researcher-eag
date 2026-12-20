import pytest

from trusted_researcher.governance import (
    AccessPurpose,
    ContentAccessRequest,
    EgressRequest,
    EgressTrust,
    ModelAccessRequest,
    ModelDeployment,
    OutboundDataClass,
    Sensitivity,
    decide_content_access,
    decide_egress,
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
    assert decision.allowed
    assert decision.use_projection
    assert decision.reason_code == "member_projection_required"


@pytest.mark.parametrize(
    "purpose", [AccessPurpose.DISPLAY, AccessPurpose.EXPORT]
)
def test_authorized_user_can_view_and_export_their_raw_content(purpose: AccessPurpose) -> None:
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
    assert not decision.use_projection
    assert decision.raw_allowed


def test_ordinary_logs_still_require_projection() -> None:
    decision = decide_content_access(
        ContentAccessRequest(
            sensitivity=Sensitivity.CONFIDENTIAL,
            purpose=AccessPurpose.LOG,
            member_role="owner",
            can_view_raw=True,
        )
    )
    assert decision.allowed
    assert decision.use_projection


def test_public_research_can_be_sent_to_external_provider() -> None:
    decision = decide_egress(
        EgressRequest(
            destination="search-provider",
            trust=EgressTrust.PUBLIC_EXTERNAL,
            data_classes={OutboundDataClass.PUBLIC_SOURCE},
        )
    )
    assert decision.allowed


def test_credentials_must_never_enter_content_payload() -> None:
    decision = decide_egress(
        EgressRequest(
            destination="model-provider",
            trust=EgressTrust.APPROVED_PROCESSOR,
            data_classes={OutboundDataClass.PUBLIC_SOURCE, OutboundDataClass.CREDENTIAL},
            user_authorized=True,
        )
    )
    assert not decision.allowed
    assert decision.reason_code == "credential_in_content_payload"


def test_private_user_content_requires_authorization_and_minimization_for_public_external() -> None:
    denied = decide_egress(
        EgressRequest(
            destination="search-provider",
            trust=EgressTrust.PUBLIC_EXTERNAL,
            data_classes={OutboundDataClass.USER_CONTENT},
            user_authorized=True,
        )
    )
    allowed = decide_egress(
        EgressRequest(
            destination="search-provider",
            trust=EgressTrust.PUBLIC_EXTERNAL,
            data_classes={OutboundDataClass.USER_CONTENT},
            user_authorized=True,
            data_minimized=True,
        )
    )
    assert not denied.allowed
    assert allowed.allowed
