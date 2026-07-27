"""Build publisher, duplicate, upstream, and independence relationships."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from .contracts import EvidenceDirectness, SourceAccessStatus, SourceDocument, SourceType
from .fingerprints import ContentFingerprint, compare_fingerprints, is_near_duplicate
from trusted_researcher.acquisition.urls import normalize_url


class SourceClusterPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: str
    key: str
    representative_source_id: UUID
    member_source_ids: list[UUID]
    reasons: list[str]


class SourceRelationPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_source_id: UUID
    to_source_id: UUID
    relation_type: str
    confidence: float = Field(ge=0, le=1)
    method: str
    reasons: list[str]
    review_status: str


class SourceGraph(BaseModel):
    model_config = ConfigDict(extra="forbid")

    clusters: list[SourceClusterPlan]
    relations: list[SourceRelationPlan]
    source_page_count: int
    independent_source_cluster_count: int


class _UnionFind:
    def __init__(self, values: list[UUID]) -> None:
        self.parent = {value: value for value in values}

    def find(self, value: UUID) -> UUID:
        if self.parent[value] != value:
            self.parent[value] = self.find(self.parent[value])
        return self.parent[value]

    def union(self, left: UUID, right: UUID) -> None:
        left_root = self.find(left)
        right_root = self.find(right)
        if left_root != right_root:
            first, second = sorted((left_root, right_root), key=str)
            self.parent[second] = first


def _stable_key(prefix: str, documents: list[SourceDocument]) -> str:
    identity = "\n".join(sorted(document.normalized_url for document in documents))
    return f"{prefix}:{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:24]}"


def _representative(documents: list[SourceDocument]) -> SourceDocument:
    source_priority = {
        SourceType.REGULATORY_FILING: 0,
        SourceType.GOVERNMENT: 1,
        SourceType.ACADEMIC: 2,
        SourceType.OFFICIAL_POLICY: 3,
        SourceType.OFFICIAL_PRODUCT: 4,
        SourceType.INDEPENDENT_JOURNALISM: 5,
        SourceType.INDEPENDENT_ANALYSIS: 6,
        SourceType.COMMUNITY: 7,
        SourceType.VENDOR_MARKETING: 8,
        SourceType.COMPETITOR_CONTENT: 9,
        SourceType.PRESS_RELEASE_SYNDICATION: 10,
        SourceType.SEO_AGGREGATOR: 11,
        SourceType.UNKNOWN: 12,
    }
    access_priority = {SourceAccessStatus.FETCHED: 0, SourceAccessStatus.DISCOVERED_ONLY: 1}
    directness_priority = {
        EvidenceDirectness.PRIMARY: 0,
        EvidenceDirectness.SECONDARY: 1,
        EvidenceDirectness.TERTIARY: 2,
        EvidenceDirectness.LEAD_ONLY: 3,
        EvidenceDirectness.UNKNOWN: 4,
    }
    return min(
        documents,
        key=lambda document: (
            access_priority.get(document.access_status, 2),
            directness_priority[document.assessment.evidence_directness],
            source_priority[document.assessment.source_type],
            document.normalized_url,
        ),
    )


def _fingerprint(document: SourceDocument) -> ContentFingerprint | None:
    if not document.normalized_text_sha256 or not document.simhash64 or document.minhash_signature is None:
        return None
    return ContentFingerprint(
        normalized_text_sha256=document.normalized_text_sha256,
        simhash64=document.simhash64,
        minhash_signature=document.minhash_signature,
        shingle_count=1,
    )


def build_source_graph(
    documents: list[SourceDocument],
    *,
    additional_relations: list[SourceRelationPlan] | None = None,
) -> SourceGraph:
    by_id = {document.id: document for document in documents}
    independence = _UnionFind(list(by_id))
    content = _UnionFind(list(by_id))
    relations: list[SourceRelationPlan] = []
    relation_keys: set[tuple[UUID, UUID, str]] = set()
    translated_source_ids: set[UUID] = set()

    def add_relation(relation: SourceRelationPlan) -> None:
        key = (relation.from_source_id, relation.to_source_id, relation.relation_type)
        if key not in relation_keys:
            relations.append(relation)
            relation_keys.add(key)

    for relation in additional_relations or []:
        if (
            relation.from_source_id not in by_id
            or relation.to_source_id not in by_id
        ):
            continue
        add_relation(relation)
        if (
            relation.relation_type == "translation_duplicate"
            and relation.review_status == "confirmed"
        ):
            content.union(relation.from_source_id, relation.to_source_id)
            independence.union(relation.from_source_id, relation.to_source_id)
            translated_source_ids.update(
                {relation.from_source_id, relation.to_source_id}
            )

    by_domain: dict[str, list[SourceDocument]] = defaultdict(list)
    for document in documents:
        by_domain[document.registrable_domain].append(document)
    for domain_documents in by_domain.values():
        for document in domain_documents[1:]:
            independence.union(domain_documents[0].id, document.id)

    for index, left in enumerate(documents):
        left_fingerprint = _fingerprint(left)
        if left_fingerprint is None:
            continue
        for right in documents[index + 1 :]:
            right_fingerprint = _fingerprint(right)
            if right_fingerprint is None:
                continue
            similarity = compare_fingerprints(left_fingerprint, right_fingerprint)
            if not is_near_duplicate(similarity):
                continue
            content.union(left.id, right.id)
            independence.union(left.id, right.id)
            exact = similarity.exact
            representative = _representative([left, right])
            derivative = right if representative.id == left.id else left
            add_relation(
                SourceRelationPlan(
                    from_source_id=derivative.id,
                    to_source_id=representative.id,
                    relation_type="exact_duplicate" if exact else "near_duplicate",
                    confidence=1.0 if exact else min(similarity.minhash_similarity, similarity.simhash_similarity),
                    method="fingerprint",
                    reasons=[
                        "normalized_content_hash_equal" if exact else "simhash_and_minhash_threshold_passed",
                        f"simhash_similarity={similarity.simhash_similarity:.3f}",
                        f"minhash_similarity={similarity.minhash_similarity:.3f}",
                    ],
                    review_status="confirmed" if exact else "pending",
                )
            )
            add_relation(
                SourceRelationPlan(
                    from_source_id=derivative.id,
                    to_source_id=representative.id,
                    relation_type="upstream_source",
                    confidence=1.0 if exact else min(similarity.minhash_similarity, similarity.simhash_similarity),
                    method="fingerprint",
                    reasons=["duplicate_content_representative_selected_by_access_directness_and_source_type"],
                    review_status="confirmed" if exact else "pending",
                )
            )

    by_url = {document.normalized_url: document for document in documents}
    for document in documents:
        canonical_url = document.discovery_metadata.get("canonical_url")
        if canonical_url:
            try:
                target = by_url.get(normalize_url(canonical_url))
            except ValueError:
                target = None
            if target and target.id != document.id:
                add_relation(
                    SourceRelationPlan(
                        from_source_id=document.id,
                        to_source_id=target.id,
                        relation_type="canonical_of",
                        confidence=1.0,
                        method="rules",
                        reasons=["explicit_html_canonical_link"],
                        review_status="confirmed",
                    )
                )
                add_relation(
                    SourceRelationPlan(
                        from_source_id=document.id,
                        to_source_id=target.id,
                        relation_type="upstream_source",
                        confidence=1.0,
                        method="rules",
                        reasons=["explicit_html_canonical_link_identifies_upstream"],
                        review_status="confirmed",
                    )
                )
                independence.union(document.id, target.id)
        for linked_url in document.discovery_metadata.get("outbound_urls", []):
            try:
                target = by_url.get(normalize_url(linked_url))
            except ValueError:
                target = None
            if target and target.id != document.id:
                add_relation(
                    SourceRelationPlan(
                        from_source_id=document.id,
                        to_source_id=target.id,
                        relation_type="cites",
                        confidence=1.0,
                        method="rules",
                        reasons=["explicit_hyperlink_to_preserved_task_source"],
                        review_status="confirmed",
                    )
                )

    clusters: list[SourceClusterPlan] = []
    for domain, members in sorted(by_domain.items()):
        representative = _representative(members)
        clusters.append(
            SourceClusterPlan(
                kind="publisher_family",
                key=f"publisher:{domain}",
                representative_source_id=representative.id,
                member_source_ids=sorted((member.id for member in members), key=str),
                reasons=["same_registrable_publisher_domain"],
            )
        )

    content_groups: dict[UUID, list[SourceDocument]] = defaultdict(list)
    for document in documents:
        content_groups[content.find(document.id)].append(document)
    for members in content_groups.values():
        if len(members) < 2:
            continue
        representative = _representative(members)
        exact = len({member.normalized_text_sha256 for member in members}) == 1
        clusters.append(
            SourceClusterPlan(
                kind=(
                    "translated_duplicate"
                    if any(member.id in translated_source_ids for member in members)
                    else "exact_content"
                    if exact
                    else "near_duplicate"
                ),
                key=_stable_key("content", members),
                representative_source_id=representative.id,
                member_source_ids=sorted((member.id for member in members), key=str),
                reasons=[
                    "cross_language_semantic_identity_confirmed"
                    if any(member.id in translated_source_ids for member in members)
                    else "normalized_content_hash_equal"
                    if exact
                    else "near_duplicate_graph_component"
                ],
            )
        )

    independent_groups: dict[UUID, list[SourceDocument]] = defaultdict(list)
    for document in documents:
        independent_groups[independence.find(document.id)].append(document)
    for members in independent_groups.values():
        representative = _representative(members)
        clusters.append(
            SourceClusterPlan(
                kind="independence",
                key=_stable_key("independence", members),
                representative_source_id=representative.id,
                member_source_ids=sorted((member.id for member in members), key=str),
                reasons=["same_publisher_or_shared_content_upstream"],
            )
        )

    return SourceGraph(
        clusters=clusters,
        relations=relations,
        source_page_count=len(documents),
        independent_source_cluster_count=len(independent_groups),
    )
