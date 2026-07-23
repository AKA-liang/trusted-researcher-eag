"""Explainable contracts for source quality and independence assessment."""

from __future__ import annotations

from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from trusted_researcher.acquisition.contracts import AccessStatus
from trusted_researcher.acquisition.urls import normalize_url


class SourceType(StrEnum):
    OFFICIAL_PRODUCT = "official_product"
    OFFICIAL_POLICY = "official_policy"
    GOVERNMENT = "government"
    REGULATORY_FILING = "regulatory_filing"
    ACADEMIC = "academic"
    INDEPENDENT_JOURNALISM = "independent_journalism"
    INDEPENDENT_ANALYSIS = "independent_analysis"
    VENDOR_MARKETING = "vendor_marketing"
    COMPETITOR_CONTENT = "competitor_content"
    PRESS_RELEASE_SYNDICATION = "press_release_syndication"
    SEO_AGGREGATOR = "seo_aggregator"
    COMMUNITY = "community"
    UNKNOWN = "unknown"


class EvidenceDirectness(StrEnum):
    PRIMARY = "primary"
    SECONDARY = "secondary"
    TERTIARY = "tertiary"
    LEAD_ONLY = "lead_only"
    UNKNOWN = "unknown"


class Independence(StrEnum):
    FIRST_PARTY = "first_party"
    INDEPENDENT = "independent"
    INTERESTED_THIRD_PARTY = "interested_third_party"
    COMMUNITY = "community"
    UNKNOWN = "unknown"


class PublisherRelationship(StrEnum):
    SUBJECT = "subject"
    COMPETITOR = "competitor"
    COMMERCIAL_VENDOR = "commercial_vendor"
    MEDIA = "media"
    ACADEMIC = "academic"
    GOVERNMENT = "government"
    COMMUNITY = "community"
    UNKNOWN = "unknown"


class Timeliness(StrEnum):
    CURRENT = "current"
    DATED = "dated"
    STALE = "stale"
    UNDATED = "undated"
    FUTURE = "future"
    UNKNOWN = "unknown"


class ConflictRisk(StrEnum):
    NONE = "none"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    UNKNOWN = "unknown"


class ClassificationMethod(StrEnum):
    RULES = "rules"
    MODEL_SUGGESTION = "model_suggestion"
    HUMAN = "human"


class ReviewStatus(StrEnum):
    PENDING = "pending"
    CONFIRMED = "confirmed"
    AUTO_CONFIRMED = "auto_confirmed"
    OVERRIDDEN = "overridden"


class SourceAccessStatus(StrEnum):
    DISCOVERED_ONLY = "discovered_only"
    FETCHED = AccessStatus.FETCHED.value
    BLOCKED = AccessStatus.BLOCKED.value
    PAYWALLED = AccessStatus.PAYWALLED.value
    ROBOTS_DENIED = AccessStatus.ROBOTS_DENIED.value
    FAILED = AccessStatus.FAILED.value


class DomainPolicy(BaseModel):
    """Task-specific domain knowledge supplied to the transparent rule engine."""

    model_config = ConfigDict(extra="forbid")

    subject_domains: set[str] = Field(default_factory=set)
    competitor_domains: set[str] = Field(default_factory=set)
    vendor_marketing_domains: set[str] = Field(default_factory=set)
    independent_media_domains: set[str] = Field(default_factory=set)
    seo_aggregator_domains: set[str] = Field(default_factory=set)

    @field_validator("subject_domains", "competitor_domains", "vendor_marketing_domains", "independent_media_domains", "seo_aggregator_domains")
    @classmethod
    def normalize_domains(cls, values: set[str]) -> set[str]:
        return {value.strip().lower().lstrip(".").rstrip(".") for value in values if value.strip()}


class SourceObservation(BaseModel):
    """Inputs available to classification; discovery snippets remain non-evidence."""

    model_config = ConfigDict(extra="forbid")

    url: str
    title: str = ""
    snippet: str = ""
    body_text: str | None = None
    author: str | None = None
    publisher: str | None = None
    published_at: datetime | None = None
    updated_at: datetime | None = None
    access_status: SourceAccessStatus = SourceAccessStatus.DISCOVERED_ONLY
    discovery_only: bool = True
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        normalize_url(value)
        return value


class SourceAssessment(BaseModel):
    """Separate quality dimensions. Deliberately has no opaque aggregate score."""

    model_config = ConfigDict(extra="forbid")

    source_type: SourceType
    evidence_directness: EvidenceDirectness
    independence: Independence
    publisher_relationship: PublisherRelationship
    timeliness: Timeliness
    conflict_risk: ConflictRisk
    classification_method: ClassificationMethod = ClassificationMethod.RULES
    classification_confidence: float = Field(ge=0, le=1)
    reasons: list[str] = Field(min_length=1)
    review_status: ReviewStatus = ReviewStatus.PENDING
    needs_review: bool = True


class SourceDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID = Field(default_factory=uuid4)
    task_id: UUID
    artifact_id: UUID | None = None
    original_url: str
    normalized_url: str
    registrable_domain: str
    title: str = ""
    publisher: str | None = None
    author: str | None = None
    published_at: datetime | None = None
    updated_at: datetime | None = None
    access_status: SourceAccessStatus
    content_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    normalized_text_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    simhash64: str | None = Field(default=None, pattern=r"^[0-9a-f]{16}$")
    minhash_signature: list[int] | None = None
    assessment: SourceAssessment
    discovery_metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


def assess_timeliness(
    *, published_at: datetime | None, updated_at: datetime | None, as_of: date | None
) -> Timeliness:
    """A conservative generic age band; claim-specific freshness is evaluated later."""

    if as_of is None:
        return Timeliness.UNKNOWN
    observed = updated_at or published_at
    if observed is None:
        return Timeliness.UNDATED
    observed_date = observed.date()
    if observed_date > as_of:
        return Timeliness.FUTURE
    age_days = (as_of - observed_date).days
    if age_days <= 366:
        return Timeliness.CURRENT
    if age_days <= 3 * 366:
        return Timeliness.DATED
    return Timeliness.STALE
