"""Source quality, independence, and duplicate detection primitives."""

from .classification import classify_source
from .contracts import (
    ClassificationMethod,
    ConflictRisk,
    EvidenceDirectness,
    Independence,
    PublisherRelationship,
    ReviewStatus,
    SourceAssessment,
    SourceDocument,
    SourceObservation,
    SourceType,
    Timeliness,
)
from .fingerprints import ContentFingerprint, build_content_fingerprint, cluster_documents

__all__ = [
    "ClassificationMethod",
    "ConflictRisk",
    "ContentFingerprint",
    "EvidenceDirectness",
    "Independence",
    "PublisherRelationship",
    "ReviewStatus",
    "SourceAssessment",
    "SourceDocument",
    "SourceObservation",
    "SourceType",
    "Timeliness",
    "build_content_fingerprint",
    "classify_source",
    "cluster_documents",
]
