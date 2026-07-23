from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from uuid import UUID

from trusted_researcher.source_quality.classification import classify_source
from trusted_researcher.source_quality.calibration import evaluate_calibration
from trusted_researcher.source_quality.contracts import (
    ConflictRisk,
    DomainPolicy,
    EvidenceDirectness,
    Independence,
    PublisherRelationship,
    SourceAccessStatus,
    SourceAssessment,
    SourceDocument,
    SourceObservation,
    SourceType,
    Timeliness,
)
from trusted_researcher.source_quality.evaluation import evaluate_manifest
from trusted_researcher.source_quality.fingerprints import (
    DuplicateDocument,
    build_content_fingerprint,
    cluster_documents,
    compare_fingerprints,
    is_near_duplicate,
)
from trusted_researcher.source_quality.graph import build_source_graph
from trusted_researcher.source_quality.task_runner import _extract_document_links, build_task_documents
from trusted_researcher.source_quality.verification import score_web_verification


POLICY = DomainPolicy(
    subject_domains={"cursor.com"},
    competitor_domains={"augmentcode.com"},
    vendor_marketing_domains={"checkmarx.com"},
)


def test_discovery_snippet_never_becomes_direct_evidence() -> None:
    assessment = classify_source(
        SourceObservation(
            url="https://cursor.com/privacy",
            title="Privacy Policy",
            snippet="Code is not used for training.",
        ),
        POLICY,
        as_of=date(2026, 7, 20),
    )
    assert assessment.source_type == SourceType.OFFICIAL_POLICY
    assert assessment.evidence_directness == EvidenceDirectness.LEAD_ONLY
    assert "discovery_metadata_only_not_admissible_as_evidence" in assessment.reasons


def test_fetched_official_policy_is_primary_but_first_party() -> None:
    assessment = classify_source(
        SourceObservation(
            url="https://trust.cursor.com/faq",
            title="Trust Center FAQ",
            body_text="Security and privacy controls",
            access_status=SourceAccessStatus.FETCHED,
            discovery_only=False,
        ),
        POLICY,
        as_of=date(2026, 7, 20),
    )
    assert assessment.source_type == SourceType.OFFICIAL_POLICY
    assert assessment.evidence_directness == EvidenceDirectness.PRIMARY
    assert assessment.independence == Independence.FIRST_PARTY
    assert assessment.conflict_risk == ConflictRisk.HIGH


def test_unknown_publisher_does_not_get_false_independence() -> None:
    assessment = classify_source(
        SourceObservation(url="https://writer.example/cursor-security", title="Cursor security notes"),
        POLICY,
    )
    assert assessment.source_type == SourceType.INDEPENDENT_ANALYSIS
    assert assessment.independence == Independence.UNKNOWN
    assert assessment.needs_review


def test_known_independent_media_is_automatically_classified_but_not_primary() -> None:
    assessment = classify_source(
        SourceObservation(
            url="https://www.reuters.com/markets/example",
            title="Market report",
            body_text="A sourced market report.",
            access_status=SourceAccessStatus.FETCHED,
            discovery_only=False,
        ),
        POLICY,
    )
    assert assessment.source_type == SourceType.INDEPENDENT_JOURNALISM
    assert assessment.evidence_directness == EvidenceDirectness.SECONDARY
    assert assessment.independence == Independence.INDEPENDENT
    assert assessment.needs_review is False


def test_configured_commercial_vendor_is_not_independent() -> None:
    assessment = classify_source(
        SourceObservation(url="https://checkmarx.com/learn/cursor-security", title="Cursor Security"),
        POLICY,
    )
    assert assessment.source_type == SourceType.VENDOR_MARKETING
    assert assessment.independence == Independence.INTERESTED_THIRD_PARTY
    assert assessment.publisher_relationship == PublisherRelationship.COMMERCIAL_VENDOR


def test_exact_and_near_duplicate_fingerprints_are_separate_from_unrelated_text() -> None:
    base = (
        "The policy describes code training, operational monitoring, retention boundaries, and contract limits. "
        "Researchers preserve the dated page and do not infer negotiated terms from marketing material."
    )
    near = base + " Unknown processor behavior remains explicitly unverified."
    unrelated = "A local Docker guide starts PostgreSQL and object storage with persistent volumes."
    base_fp = build_content_fingerprint(base)
    exact_fp = build_content_fingerprint(base.upper())
    near_fp = build_content_fingerprint(near)
    unrelated_fp = build_content_fingerprint(unrelated)
    assert compare_fingerprints(base_fp, exact_fp).exact
    assert is_near_duplicate(compare_fingerprints(base_fp, near_fp))
    assert not is_near_duplicate(compare_fingerprints(base_fp, unrelated_fp))


def test_duplicate_clustering_counts_shared_copy_once() -> None:
    base = (
        "A press release announced a product partnership. Several publishers copied the same paragraphs. "
        "The copies share one upstream source and cannot be counted as independent corroboration."
    )
    clusters = cluster_documents(
        [
            DuplicateDocument(id="a", text=base),
            DuplicateDocument(id="b", text=base + " The headline was changed."),
            DuplicateDocument(id="c", text="A database migration adds source quality tables and indexes."),
        ]
    )
    groups = {frozenset(cluster.member_ids) for cluster in clusters}
    assert frozenset({"a", "b"}) in groups
    assert frozenset({"c"}) in groups


def _document(
    identifier: str,
    url: str,
    source_type: SourceType,
    text: str | None = None,
) -> SourceDocument:
    fingerprint = build_content_fingerprint(text) if text else None
    return SourceDocument(
        id=UUID(identifier),
        task_id=UUID("00000000-0000-0000-0000-000000000100"),
        original_url=url,
        normalized_url=url,
        registrable_domain=url.split("/")[2],
        access_status=SourceAccessStatus.FETCHED if text else SourceAccessStatus.DISCOVERED_ONLY,
        normalized_text_sha256=fingerprint.normalized_text_sha256 if fingerprint else None,
        simhash64=fingerprint.simhash64 if fingerprint else None,
        minhash_signature=fingerprint.minhash_signature if fingerprint else None,
        assessment=SourceAssessment(
            source_type=source_type,
            evidence_directness=EvidenceDirectness.PRIMARY if text else EvidenceDirectness.LEAD_ONLY,
            independence=Independence.FIRST_PARTY,
            publisher_relationship=PublisherRelationship.SUBJECT,
            timeliness=Timeliness.UNDATED,
            conflict_risk=ConflictRisk.HIGH,
            classification_confidence=0.99,
            reasons=["test"],
            needs_review=False,
        ),
    )


def test_independence_graph_unions_same_publisher_and_cross_domain_copy() -> None:
    copied = (
        "A vendor announcement describes pricing, privacy, audit logs, administration, and contract boundaries. "
        "This paragraph is long enough to create a stable content fingerprint for duplicate detection."
    )
    documents = [
        _document("00000000-0000-0000-0000-000000000001", "https://cursor.com/a", SourceType.OFFICIAL_PRODUCT, copied),
        _document("00000000-0000-0000-0000-000000000002", "https://cursor.com/b", SourceType.OFFICIAL_POLICY),
        _document("00000000-0000-0000-0000-000000000003", "https://copy.example/repost", SourceType.PRESS_RELEASE_SYNDICATION, copied),
        _document("00000000-0000-0000-0000-000000000004", "https://independent.example/report", SourceType.INDEPENDENT_ANALYSIS),
    ]
    graph = build_source_graph(documents)
    assert graph.source_page_count == 4
    assert graph.independent_source_cluster_count == 2
    assert any(relation.relation_type == "exact_duplicate" for relation in graph.relations)
    assert any(relation.relation_type == "upstream_source" for relation in graph.relations)


def test_task_document_build_uses_fetched_blocks_not_snippet_as_content() -> None:
    task_id = UUID("00000000-0000-0000-0000-000000000100")
    discovery = [
        {
            "queries": [
                {
                    "id": "Q1",
                    "intent": "counterevidence_discovery",
                    "providers": [
                        {
                            "provider": "exa",
                            "candidates": [
                                {
                                    "id": "lead-1",
                                    "url": "https://writer.example/cursor",
                                    "title": "Cursor notes",
                                    "snippet": "This is only a search snippet.",
                                }
                            ],
                        }
                    ],
                }
            ]
        }
    ]
    documents = build_task_documents(
        task_id=task_id,
        discovery_artifacts=discovery,
        fetch_by_url={},
        text_by_url={},
        policy=POLICY,
        as_of=date(2026, 7, 20),
    )
    assert len(documents) == 1
    assert documents[0].content_sha256 is None
    assert documents[0].normalized_text_sha256 is None
    assert documents[0].assessment.evidence_directness == EvidenceDirectness.LEAD_ONLY
    assert documents[0].discovery_metadata["snippet_is_evidence"] is False


def test_html_links_create_replayable_citation_and_canonical_clues() -> None:
    links = _extract_document_links(
        b'<html><head><link rel="canonical" href="https://cursor.com/report"></head>'
        b'<body><a href="/privacy">Privacy</a></body></html>',
        "text/html",
        "https://copy.example/repost",
    )
    assert links["canonical_url"] == "https://cursor.com/report"
    assert links["outbound_urls"] == ["https://copy.example/privacy"]

    upstream = _document(
        "00000000-0000-0000-0000-000000000010",
        "https://cursor.com/report",
        SourceType.OFFICIAL_POLICY,
    )
    derivative = _document(
        "00000000-0000-0000-0000-000000000011",
        "https://copy.example/repost",
        SourceType.INDEPENDENT_ANALYSIS,
    )
    derivative.discovery_metadata = {
        "canonical_url": "https://cursor.com/report",
        "outbound_urls": ["https://cursor.com/report"],
    }
    graph = build_source_graph([upstream, derivative])
    assert graph.independent_source_cluster_count == 1
    assert {relation.relation_type for relation in graph.relations} == {
        "canonical_of",
        "upstream_source",
        "cites",
    }


def test_frozen_source_quality_manifest_passes() -> None:
    result = evaluate_manifest(Path("evals/source_quality/source_quality_v0.1.json"))
    assert result["classification_accuracy"] >= 0.9
    assert result["near_duplicate_metrics"]["f1"] >= 0.9
    assert result["passed"]


def test_human_calibration_requires_enough_valid_labels(tmp_path: Path) -> None:
    review_path = tmp_path / "review.json"
    items = [
        {
            "sample_id": f"S{index}",
            "url": f"https://example.com/{index}",
            "system_source_type": "community",
            "human_source_type": "community" if index < 9 else "independent_analysis",
            "human_notes": None,
        }
        for index in range(10)
    ]
    review_path.write_text(json.dumps({"task_id": "task", "items": items}), encoding="utf-8")
    result = evaluate_calibration(review_path)
    assert result["accuracy"] == 0.9
    assert result["status"] == "passed"


def test_owner_authorized_ai_verification_is_not_labeled_human(tmp_path: Path) -> None:
    verification_path = tmp_path / "verification.json"
    report_path = tmp_path / "report.json"
    items = [
        {
            "id": f"V{index}",
            "url": f"https://example.com/{index}",
            "initial_system_source_type": "seo_aggregator",
            "verified_source_type": "independent_analysis",
            "basis": "publisher methodology reviewed",
        }
        for index in range(10)
    ]
    verification_path.write_text(
        json.dumps(
            {
                "task_id": "task",
                "reviewer_type": "ai_web_verification",
                "owner_authorized": True,
                "items": items,
            }
        ),
        encoding="utf-8",
    )
    report_path.write_text(
        json.dumps(
            {
                "counterevidence_candidates": [
                    {
                        "normalized_url": item["url"],
                        "assessment": {"source_type": "independent_analysis"},
                    }
                    for item in items
                ]
            }
        ),
        encoding="utf-8",
    )
    result = score_web_verification(verification_path, report_path)
    assert result["reviewer_type"] == "ai_web_verification"
    assert result["initial_accuracy"] == 0
    assert result["current_accuracy"] == 1
    assert result["passed"]
