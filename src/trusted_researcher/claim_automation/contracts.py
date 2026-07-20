"""Strict candidate Claim output schema."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ClaimType(StrEnum):
    QUANTITATIVE = "quantitative"
    CAPABILITY = "capability"
    POLICY = "policy"
    RETENTION = "retention"
    AUDIT = "audit"
    LIMITATION = "limitation"
    CONFLICT = "conflict"


class CandidateEvidenceRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    block_id: UUID
    exact_quote: str = Field(min_length=1)
    relation: Literal["supports", "refutes", "qualifies", "context"]


class GeneratedClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    external_id: str = Field(pattern=r"^F4-A[0-9]{3}$")
    statement: str = Field(min_length=1)
    source_language_statement: str = Field(min_length=1)
    claim_type: ClaimType
    subject: str = Field(min_length=1)
    temporal_scope: str | None = None
    numeric_value: str | None = None
    unit: str | None = None
    billing_basis: str | None = None
    qualifiers: list[str] = Field(default_factory=list)
    materiality: Literal["material", "non_material"] = "material"
    model_confidence: float = Field(ge=0, le=1)
    status: Literal["proposed"] = "proposed"
    evidence: list[CandidateEvidenceRef] = Field(min_length=1)

    @field_validator("qualifiers")
    @classmethod
    def unique_qualifiers(cls, values: list[str]) -> list[str]:
        return list(dict.fromkeys(item.strip() for item in values if item.strip()))

    @field_validator("numeric_value", mode="before")
    @classmethod
    def normalize_numeric_value(cls, value: object) -> object:
        if isinstance(value, (int, float)):
            return str(value)
        return value

    @model_validator(mode="after")
    def quantitative_fields(self) -> "GeneratedClaim":
        if self.claim_type == ClaimType.QUANTITATIVE:
            missing = [
                name
                for name in ("temporal_scope", "numeric_value", "unit", "billing_basis")
                if not getattr(self, name)
            ]
            if missing:
                raise ValueError(f"quantitative claim missing fields: {missing}")
        return self


class GeneratedClaimBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = "0.1.0"
    claims: list[GeneratedClaim] = Field(min_length=1, max_length=30)
    generation_notes: list[str] = Field(default_factory=list)
    omitted_uncertain_topics: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_ids(self) -> "GeneratedClaimBatch":
        ids = [claim.external_id for claim in self.claims]
        if len(ids) != len(set(ids)):
            raise ValueError("generated claim IDs must be unique")
        return self


class ClaimGenerationBatchSpec(BaseModel):
    """A bounded generation unit small enough for reliable structured output."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    topic_ids: list[str] = Field(min_length=1)
    minimum_claims: int = Field(ge=1, le=10)
    maximum_claims: int = Field(ge=1, le=10)
    max_input_blocks: int = Field(default=10, ge=2, le=30)
    max_output_tokens: int = Field(default=6000, ge=1000, le=16000)

    @model_validator(mode="after")
    def valid_range(self) -> "ClaimGenerationBatchSpec":
        if self.minimum_claims > self.maximum_claims:
            raise ValueError("batch minimum_claims cannot exceed maximum_claims")
        if len(self.topic_ids) != len(set(self.topic_ids)):
            raise ValueError("batch topic_ids must be unique")
        return self


class ModelPricingSpec(BaseModel):
    """Versioned price snapshot used for reproducible cost estimation."""

    model_config = ConfigDict(extra="forbid")

    currency: str = Field(min_length=3, max_length=3)
    input_cache_hit_per_million: float = Field(ge=0)
    input_cache_miss_per_million: float = Field(ge=0)
    output_per_million: float = Field(ge=0)
    source_url: str = Field(min_length=1)
    as_of: str = Field(min_length=1)


class ClaimGenerationSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = "0.1.0"
    id: str = Field(min_length=1)
    task_id: UUID
    as_of: str
    provider: Literal["deepseek"] = "deepseek"
    model: str = Field(min_length=1)
    owner_authorized: bool = True
    target_language: str = "zh-CN"
    source_language: str = "en"
    max_input_blocks: int = Field(default=30, ge=5, le=100)
    max_output_tokens: int = Field(default=8000, ge=1000, le=32000)
    minimum_claims: int = Field(default=7, ge=1, le=30)
    maximum_claims: int = Field(default=16, ge=1, le=30)
    required_topic_ids: list[str] = Field(min_length=1)
    batches: list[ClaimGenerationBatchSpec] = Field(min_length=1)
    pricing: ModelPricingSpec

    @model_validator(mode="after")
    def claim_range(self) -> "ClaimGenerationSpec":
        if self.minimum_claims > self.maximum_claims:
            raise ValueError("minimum_claims cannot exceed maximum_claims")
        batch_topics = [topic for batch in self.batches for topic in batch.topic_ids]
        if len(batch_topics) != len(set(batch_topics)):
            raise ValueError("a topic may appear in only one generation batch")
        if set(batch_topics) != set(self.required_topic_ids):
            raise ValueError("generation batches must cover required_topic_ids exactly")
        batch_minimum = sum(batch.minimum_claims for batch in self.batches)
        batch_maximum = sum(batch.maximum_claims for batch in self.batches)
        if batch_minimum != self.minimum_claims or batch_maximum != self.maximum_claims:
            raise ValueError("batch claim ranges must sum to the generation claim range")
        return self


class ClaimRepairSpec(BaseModel):
    """Explicit, reviewable changes for one candidate revision."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = "0.1.0"
    id: str = Field(min_length=1)
    task_id: UUID
    generation_id: str = Field(min_length=1)
    candidate_external_id: str = Field(pattern=r"^F4-A[0-9]{3}$")
    expected_from_revision_no: int = Field(ge=1)
    expected_failure_reasons: list[str] = Field(min_length=1)
    actor_id: str = Field(min_length=1)
    method: Literal["rule_repair", "ai_suggested_user_approved", "human_edit"]
    rationale: str = Field(min_length=1)
    evidence_immutable: Literal[True] = True
    proposed_changes: dict[str, object] = Field(min_length=1)

    @field_validator("proposed_changes")
    @classmethod
    def restrict_repair_fields(cls, value: dict[str, object]) -> dict[str, object]:
        allowed = {
            "statement",
            "source_language_statement",
            "claim_type",
            "subject",
            "temporal_scope",
            "numeric_value",
            "unit",
            "billing_basis",
            "qualifiers",
            "materiality",
        }
        forbidden = set(value) - allowed
        if forbidden:
            raise ValueError(f"repair cannot change protected fields: {sorted(forbidden)}")
        return value
