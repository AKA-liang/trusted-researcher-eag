"""Fail-closed model-routing policy for task-scoped sensitive data."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict


class Sensitivity(StrEnum):
    PUBLIC = "public"
    INTERNAL = "internal"
    CONFIDENTIAL = "confidential"
    RESTRICTED = "restricted"


class ModelDeployment(StrEnum):
    REMOTE_SHARED = "remote_shared"
    APPROVED_PRIVATE = "approved_private"
    LOCAL = "local"


class ModelAccessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sensitivity: Sensitivity
    deployment: ModelDeployment
    sends_raw_content: bool
    endpoint_approved: bool = False
    task_owner_authorized: bool = False
    data_minimized: bool = False


class ModelAccessDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allowed: bool
    reason_code: str
    audit_required: bool = True


class AccessPurpose(StrEnum):
    ANALYSIS = "analysis"
    DISPLAY = "display"
    EXPORT = "export"
    LOG = "log"


class EgressTrust(StrEnum):
    LOCAL = "local"
    PUBLIC_EXTERNAL = "public_external"
    APPROVED_PROCESSOR = "approved_processor"


class OutboundDataClass(StrEnum):
    PUBLIC_SOURCE = "public_source"
    USER_CONTENT = "user_content"
    PRIVATE_ARTIFACT = "private_artifact"
    CREDENTIAL = "credential"


class ContentAccessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sensitivity: Sensitivity
    purpose: AccessPurpose
    member_role: str | None = None
    can_view_raw: bool = False
    raw_requested: bool = False


class ContentAccessDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allowed: bool
    raw_allowed: bool
    use_projection: bool
    reason_code: str
    audit_required: bool = True


class EgressRequest(BaseModel):
    """Classify content payloads separately from provider authentication headers."""

    model_config = ConfigDict(extra="forbid")

    destination: str
    trust: EgressTrust
    data_classes: set[OutboundDataClass]
    user_authorized: bool = False
    data_minimized: bool = False


class EgressDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allowed: bool
    reason_code: str
    audit_required: bool = True


def decide_model_access(request: ModelAccessRequest) -> ModelAccessDecision:
    """Decide before building a model request; unknown/unsafe cases fail closed."""

    if request.deployment == ModelDeployment.LOCAL:
        return ModelAccessDecision(allowed=True, reason_code="local_processing")

    if request.sensitivity == Sensitivity.RESTRICTED:
        return ModelAccessDecision(allowed=False, reason_code="restricted_remote_forbidden")

    if request.deployment == ModelDeployment.APPROVED_PRIVATE:
        if not request.endpoint_approved:
            return ModelAccessDecision(allowed=False, reason_code="private_endpoint_not_approved")
        if request.sends_raw_content and not request.task_owner_authorized:
            return ModelAccessDecision(allowed=False, reason_code="raw_content_requires_owner_authorization")
        return ModelAccessDecision(allowed=True, reason_code="approved_private_endpoint")

    if request.sensitivity == Sensitivity.PUBLIC:
        return ModelAccessDecision(allowed=True, reason_code="public_remote_processing")

    if request.sends_raw_content:
        return ModelAccessDecision(allowed=False, reason_code="sensitive_raw_remote_forbidden")
    if not request.data_minimized:
        return ModelAccessDecision(allowed=False, reason_code="sensitive_remote_requires_minimization")
    if not request.task_owner_authorized:
        return ModelAccessDecision(allowed=False, reason_code="sensitive_remote_requires_owner_authorization")
    return ModelAccessDecision(allowed=True, reason_code="authorized_minimized_remote_processing")


def decide_content_access(request: ContentAccessRequest) -> ContentAccessDecision:
    """Let authorized users see their data; project only when their role requires it."""

    if request.sensitivity == Sensitivity.PUBLIC:
        return ContentAccessDecision(
            allowed=True,
            raw_allowed=True,
            use_projection=False,
            reason_code="public_content",
        )
    if request.member_role is None:
        return ContentAccessDecision(
            allowed=False,
            raw_allowed=False,
            use_projection=False,
            reason_code="task_membership_required",
        )
    if request.purpose == AccessPurpose.LOG:
        return ContentAccessDecision(
            allowed=True,
            raw_allowed=False,
            use_projection=True,
            reason_code="ordinary_log_requires_projection",
        )
    if request.raw_requested or request.purpose in {
        AccessPurpose.ANALYSIS,
        AccessPurpose.DISPLAY,
        AccessPurpose.EXPORT,
    }:
        raw_allowed = request.member_role in {"owner", "analyst"} and request.can_view_raw
        return ContentAccessDecision(
            allowed=True,
            raw_allowed=raw_allowed,
            use_projection=not raw_allowed,
            reason_code="authorized_member_raw_access" if raw_allowed else "member_projection_required",
        )
    raise ValueError(f"unsupported access purpose: {request.purpose}")


def decide_egress(request: EgressRequest) -> EgressDecision:
    """Protect user payloads sent to third parties without hiding data from the user."""

    if OutboundDataClass.CREDENTIAL in request.data_classes:
        return EgressDecision(allowed=False, reason_code="credential_in_content_payload")
    if request.trust == EgressTrust.LOCAL:
        return EgressDecision(allowed=True, reason_code="local_processing")
    private_classes = {
        OutboundDataClass.USER_CONTENT,
        OutboundDataClass.PRIVATE_ARTIFACT,
    }
    contains_private = bool(private_classes & request.data_classes)
    if not contains_private:
        return EgressDecision(allowed=True, reason_code="public_source_payload")
    if not request.user_authorized:
        return EgressDecision(allowed=False, reason_code="user_authorization_required")
    if request.trust == EgressTrust.APPROVED_PROCESSOR:
        return EgressDecision(allowed=True, reason_code="authorized_approved_processor")
    if request.data_minimized:
        return EgressDecision(allowed=True, reason_code="authorized_minimized_external_payload")
    return EgressDecision(allowed=False, reason_code="external_private_payload_requires_minimization")
