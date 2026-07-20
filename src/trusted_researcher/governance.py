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
    """Separate privileged analysis access from ordinary display/export/log access."""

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
    if request.purpose == AccessPurpose.ANALYSIS and request.raw_requested:
        raw_allowed = request.member_role in {"owner", "analyst"} and request.can_view_raw
        return ContentAccessDecision(
            allowed=raw_allowed,
            raw_allowed=raw_allowed,
            use_projection=False,
            reason_code="authorized_raw_analysis" if raw_allowed else "raw_analysis_not_authorized",
        )
    return ContentAccessDecision(
        allowed=True,
        raw_allowed=False,
        use_projection=True,
        reason_code="derived_projection_required",
    )
