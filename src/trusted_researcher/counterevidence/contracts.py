"""Strict contracts for claim-bound counterevidence research."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class CounterevidenceDimension(StrEnum):
    PRICE = "price"
    PRIVACY_MODE = "privacy_mode"
    TRAINING = "training"
    RETENTION = "retention"
    AUDIT = "audit"


class QueryStrategy(StrEnum):
    DIRECT_REFUTATION = "direct_refutation"
    SCOPE_LIMIT = "scope_limit"
    CHANGE_HISTORY = "change_history"
    ALTERNATIVE_EXPLANATION = "alternative_explanation"


class CounterevidenceStatus(StrEnum):
    NOT_STARTED = "not_started"
    SEARCHING = "searching"
    NO_COUNTEREVIDENCE_FOUND = "no_counterevidence_found"
    CONFLICT_FOUND = "conflict_found"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"


class VerificationLevel(StrEnum):
    VENDOR_STATED = "vendor_stated"
    INDEPENDENTLY_CORROBORATED = "independently_corroborated"
    INDEPENDENTLY_TESTED = "independently_tested"
    CONTRACT_VERIFIED = "contract_verified"
    AUDIT_VERIFIED = "audit_verified"
    UNKNOWN = "unknown"


class AttemptStatus(StrEnum):
    SUCCESS = "success"
    EMPTY = "empty"
    FAILED = "failed"


class GapType(StrEnum):
    INACCESSIBLE = "inaccessible"
    PAYWALLED = "paywalled"
    REQUIRES_REQUEST = "requires_request"
    NOT_PUBLIC = "not_public"
    ACQUISITION_FAILED = "acquisition_failed"
    INDEPENDENCE_UNVERIFIED = "independence_unverified"
    EVIDENCE_ABSENT = "evidence_absent"


class GapStatus(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"
    ACCEPTED_UNKNOWN = "accepted_unknown"


class ClaimResearchTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claim_external_id: str = Field(min_length=1)
    statement: str = Field(min_length=1)
    dimension: CounterevidenceDimension
    materiality: Literal["material", "non_material"] = "material"
    verification_level: VerificationLevel
    expected_source_types: list[str] = Field(min_length=1)
    counterevidence_status: CounterevidenceStatus = CounterevidenceStatus.NOT_STARTED

    @field_validator("expected_source_types")
    @classmethod
    def unique_source_types(cls, values: list[str]) -> list[str]:
        return list(dict.fromkeys(value.strip() for value in values if value.strip()))


class CounterevidenceQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    claim_ids: list[str] = Field(min_length=1)
    dimension: CounterevidenceDimension
    strategy: QueryStrategy
    text: str = Field(min_length=1, max_length=400)
    language: str = Field(default="en", min_length=2)
    freshness: str | None = None
    include_domains: list[str] = Field(default_factory=list)
    exclude_domains: list[str] = Field(default_factory=list)
    providers: list[str] = Field(default_factory=lambda: ["exa", "brave", "bocha", "searxng"])

    @field_validator("claim_ids", "providers", "include_domains", "exclude_domains")
    @classmethod
    def unique_nonempty(cls, values: list[str]) -> list[str]:
        return list(dict.fromkeys(value.strip() for value in values if value.strip()))


class CounterevidencePlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = "0.1.0"
    id: str = Field(min_length=1)
    task_id: UUID
    as_of: str
    targets: list[ClaimResearchTarget] = Field(min_length=1)
    queries: list[CounterevidenceQuery] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_coverage(self) -> "CounterevidencePlan":
        target_ids = {target.claim_external_id for target in self.targets}
        if len(target_ids) != len(self.targets):
            raise ValueError("claim research targets must be unique")
        query_ids = {query.id for query in self.queries}
        if len(query_ids) != len(self.queries):
            raise ValueError("counterevidence query IDs must be unique")
        unknown = sorted({claim_id for query in self.queries for claim_id in query.claim_ids} - target_ids)
        if unknown:
            raise ValueError(f"queries reference unknown claim IDs: {unknown}")
        required = set(QueryStrategy)
        for dimension in CounterevidenceDimension:
            dimension_targets = {target.claim_external_id for target in self.targets if target.dimension == dimension}
            if not dimension_targets:
                raise ValueError(f"missing target dimension: {dimension.value}")
            strategies = {query.strategy for query in self.queries if query.dimension == dimension}
            if strategies != required:
                missing = sorted(item.value for item in required - strategies)
                extra = sorted(item.value for item in strategies - required)
                raise ValueError(f"dimension {dimension.value} strategy mismatch; missing={missing}, extra={extra}")
            covered_claims = {
                claim_id
                for query in self.queries
                if query.dimension == dimension
                for claim_id in query.claim_ids
            }
            if not dimension_targets <= covered_claims:
                raise ValueError(f"dimension {dimension.value} leaves targets uncovered")
        return self


class CounterevidenceAttempt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query_id: str
    provider: str
    attempt_no: int = Field(default=1, ge=1)
    started_at: datetime
    finished_at: datetime
    status: AttemptStatus
    request_id: str | None = None
    elapsed_ms: float | None = Field(default=None, ge=0)
    candidate_count: int = Field(default=0, ge=0)
    unique_domain_count: int = Field(default=0, ge=0)
    unique_cluster_count: int | None = Field(default=None, ge=0)
    error_code: str | None = None
    estimated_cost: float | None = Field(default=None, ge=0)
    result_artifact_id: UUID | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> "CounterevidenceAttempt":
        if self.status == AttemptStatus.FAILED and not self.error_code:
            raise ValueError("failed attempts require error_code")
        if self.status == AttemptStatus.EMPTY and self.candidate_count != 0:
            raise ValueError("empty attempts cannot contain candidates")
        if self.status == AttemptStatus.SUCCESS and self.candidate_count == 0:
            raise ValueError("successful attempts require at least one candidate")
        return self


class EvidenceGap(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    claim_ids: list[str] = Field(min_length=1)
    dimension: CounterevidenceDimension
    gap_type: GapType
    description: str = Field(min_length=1)
    source_url: str | None = None
    access_status: str | None = None
    next_action: str = Field(min_length=1)
    status: GapStatus = GapStatus.OPEN


class CoverageCell(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dimension: CounterevidenceDimension
    claim_ids: list[str] = Field(min_length=1)
    required_strategies: list[QueryStrategy] = Field(min_length=1)
    completed_strategies: list[QueryStrategy] = Field(default_factory=list)
    successful_providers: list[str] = Field(default_factory=list)
    eligible_source_cluster_ids: list[str] = Field(default_factory=list)
    supporting_evidence_ids: list[UUID] = Field(default_factory=list)
    refuting_evidence_ids: list[UUID] = Field(default_factory=list)
    qualifying_evidence_ids: list[UUID] = Field(default_factory=list)
    conflict_ids: list[UUID] = Field(default_factory=list)
    gap_ids: list[str] = Field(default_factory=list)
    status: Literal["covered", "conflict", "insufficient", "unknown"]


class ReviewedEvidenceRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    block_id: UUID
    relation: Literal["supports", "refutes", "qualifies", "context"]
    note: str = Field(min_length=1)


class ClaimReviewDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claim_external_id: str = Field(min_length=1)
    status: Literal["proposed", "verified", "qualified", "disputed", "rejected", "unknown"]
    confidence: float = Field(ge=0, le=1)
    reasoning: str = Field(min_length=1)
    qualifiers: list[str] = Field(default_factory=list)
    verification_level: VerificationLevel
    counterevidence_status: CounterevidenceStatus
    evidence: list[ReviewedEvidenceRef] = Field(default_factory=list)


class ReviewedNewClaim(ClaimReviewDecision):
    statement: str = Field(min_length=1)
    dimension: CounterevidenceDimension
    materiality: Literal["material", "non_material"] = "material"


class ConflictMemberSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claim_external_id: str = Field(min_length=1)
    position: str = Field(min_length=1)


class ReviewedConflict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic: str = Field(min_length=1)
    status: Literal["open", "resolved", "irreducible"]
    resolution: str | None = None
    members: list[ConflictMemberSpec] = Field(min_length=2)


class CounterevidenceReviewPacket(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = "0.1.0"
    task_id: UUID
    plan_id: str = Field(min_length=1)
    reviewer_type: Literal["ai_assisted_owner_authorized"]
    human_review_completed: Literal[False] = False
    as_of: str
    decisions: list[ClaimReviewDecision] = Field(min_length=1)
    new_claims: list[ReviewedNewClaim] = Field(default_factory=list)
    conflicts: list[ReviewedConflict] = Field(default_factory=list)
    gaps: list[EvidenceGap] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_references(self) -> "CounterevidenceReviewPacket":
        decision_ids = [item.claim_external_id for item in self.decisions]
        new_ids = [item.claim_external_id for item in self.new_claims]
        if len(set(decision_ids)) != len(decision_ids):
            raise ValueError("review decisions must be unique")
        if len(set(new_ids)) != len(new_ids):
            raise ValueError("new reviewed claims must be unique")
        if set(decision_ids) & set(new_ids):
            raise ValueError("a claim cannot be both an existing and new review decision")
        known = set(decision_ids) | set(new_ids)
        for conflict in self.conflicts:
            referenced = {member.claim_external_id for member in conflict.members}
            unknown = referenced - known
            if unknown:
                raise ValueError(f"conflict references unreviewed claims: {sorted(unknown)}")
        return self
