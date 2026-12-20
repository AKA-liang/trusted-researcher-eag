from __future__ import annotations

from datetime import UTC, datetime

from trusted_researcher.api.projection import (
    _activities,
    _outcomes,
    _scope,
    _source_lanes,
    build_evidence_library,
    build_report_projection,
)


class FakeReportStore:
    def __init__(self, sensitivity: str = "public") -> None:
        self.sensitivity = sensitivity
        self.report = {
            "question": "A question",
            "status": "verified",
            "as_of": "2026-07-23",
            "generated_at": "2026-07-23T10:00:00Z",
            "publication_gate": {"passed": True, "accepted_claim_count": 1},
            "answer": [
                {
                    "claim_id": "C01",
                    "dimension_id": "D01",
                    "dimension_label": "价格",
                    "statement": "结论",
                    "evidence": [
                        {
                            "block_id": "B01",
                            "raw_artifact_id": "A01",
                            "source_url": "https://example.com/report",
                            "exact_quote": "原文证据",
                            "relation": "supports",
                            "locator": {
                                "kind": "pdf_page_region",
                                "page_number": 8,
                                "bbox": [10, 20, 30, 40],
                                "artifact_sha256": "abc123",
                                "exact_quote": "原文证据",
                                "prefix": "前文",
                                "suffix": "后文",
                            },
                            "source_assessment": {
                                "source_type": "official_filing",
                                "evidence_directness": "primary",
                                "independence": "first_party",
                                "publisher_relationship": "subject",
                                "conflict_risk": "high",
                                "review_status": "confirmed",
                                "needs_review": False,
                                "classification_method": "rules",
                                "classification_confidence": 0.99,
                                "reasons": ["official_filing"],
                                "source_id": "S01",
                            },
                        }
                    ],
                }
            ],
            "contradictions_and_boundaries": [],
            "unresolved_gaps": [],
            "methodology": ["evidence first"],
            "sources": [
                {
                    "source_id": "S01",
                    "url": "https://example.com/report",
                    "registrable_domain": "example.com",
                    "dimension_ids": ["D01"],
                    "intents": ["support"],
                    "raw_artifact_id": "A01",
                    "parsed_blocks_artifact_id": "P01",
                    "independence_cluster": "cluster:official",
                    "assessment": {
                        "source_type": "official_filing",
                        "evidence_directness": "primary",
                        "independence": "first_party",
                        "publisher_relationship": "subject",
                        "conflict_risk": "high",
                        "review_status": "confirmed",
                        "needs_review": False,
                        "classification_method": "rules",
                        "classification_confidence": 0.99,
                        "reasons": ["official_filing"],
                    },
                }
            ],
        }

    def get_task_context(self, _task_id):
        return {"title": "真实任务", "sensitivity": self.sensitivity}

    def load_json_artifacts(self, _task_id, artifact_kind):
        return [self.report] if artifact_kind == "final_research_report_json" else []

    def artifact_kind_count(self, **_kwargs):
        return 1


def test_source_lanes_only_count_replayable_fetches() -> None:
    lanes, total = _source_lanes(
        {
            "evidence_sources": [
                {
                    "status": "fetched",
                    "replayable_block_count": 4,
                    "registrable_domain": "sec.gov",
                    "content_type": "application/pdf",
                },
                {
                    "status": "blocked",
                    "replayable_block_count": 0,
                    "registrable_domain": "example.com",
                },
            ]
        }
    )

    assert total == 1
    assert lanes == [
        {"id": "filings", "label": "监管与公告", "count": 1, "icon": "official"}
    ]


def test_outcomes_are_derived_from_reports() -> None:
    outcomes = _outcomes(
        {"accepted_claim_count": 7, "dimension_coverage": [{}, {}]},
        {
            "publication_gate": {"accepted_claim_count": 9},
            "unresolved_gaps": [{}],
            "contradictions_and_boundaries": [{}, {}, {}],
        },
    )

    assert [item["value"] for item in outcomes] == [
        "9 条已验证",
        "2 个研究维度",
        "1 个待解问题",
        "3 条边界发现",
    ]


def test_scope_uses_persisted_selection() -> None:
    scope = _scope(
        {
            "dimensions": [
                {"id": "D01", "title": "价格"},
                {"id": "D02", "title": "竞争"},
            ]
        },
        None,
        {"selected_dimension_ids": ["D02"]},
    )

    assert scope == [
        {"id": "D01", "label": "价格", "selected": False},
        {"id": "D02", "label": "竞争", "selected": True},
    ]


def test_activity_projection_deduplicates_kinds() -> None:
    now = datetime(2026, 7, 23, 8, 30, tzinfo=UTC)
    activities = _activities(
        [
            {
                "id": 3,
                "event_type": "research.report.completed",
                "payload": {},
                "created_at": now,
            },
            {
                "id": 2,
                "event_type": "research.controller.completed",
                "payload": {},
                "created_at": now,
            },
            {
                "id": 1,
                "event_type": "research.plan.completed",
                "payload": {},
                "created_at": now,
            },
        ]
    )

    assert [item["kind"] for item in activities] == ["verified", "analysis"]


def test_report_projection_exposes_claim_to_evidence_path() -> None:
    report = build_report_projection(FakeReportStore(), "task-id")

    assert report["question"] == "真实任务"
    assert report["claims"][0]["evidence"][0]["exact_quote"] == "原文证据"
    assert report["claims"][0]["evidence"][0]["block_id"] == "B01"
    assert report["claims"][0]["evidence"][0]["locator"]["page_number"] == 8
    assert (
        report["claims"][0]["evidence"][0]["source_metadata"]["raw_artifact_id"]
        == "A01"
    )
    assert report["claims"][0]["independent_domain_count"] == 1
    assert report["sources"][0]["parsed_blocks_artifact_id"] == "P01"


def test_non_public_report_does_not_expose_exact_quotes() -> None:
    report = build_report_projection(FakeReportStore("internal"), "task-id")

    assert report["claims"][0]["evidence"][0]["exact_quote"] is None
    locator = report["claims"][0]["evidence"][0]["locator"]
    assert locator["page_number"] == 8
    assert "exact_quote" not in locator
    assert "prefix" not in locator
    assert "suffix" not in locator


def test_evidence_library_links_sources_to_claims() -> None:
    evidence = build_evidence_library(FakeReportStore(), "task-id")

    assert evidence["total"] == 1
    assert evidence["linked_to_claims"] == 1
    assert evidence["needs_review_count"] == 0
    assert evidence["conflict_counts"] == {"high": 1}
    assert evidence["review_counts"] == {"confirmed": 1}
    assert evidence["sources"][0]["claim_ids"] == ["C01"]
    assert evidence["sources"][0]["block_ids"] == ["B01"]
    assert (
        evidence["sources"][0]["evidence_spans"][0]["locator"]["kind"]
        == "pdf_page_region"
    )
    assert evidence["sources"][0]["raw_artifact_id"] == "A01"
    assert evidence["sources"][0]["quotes"] == ["原文证据"]


def test_non_public_evidence_library_redacts_locator_text() -> None:
    evidence = build_evidence_library(FakeReportStore("internal"), "task-id")

    source = evidence["sources"][0]
    assert source["quotes"] == []
    assert source["evidence_spans"][0]["exact_quote"] is None
    assert source["evidence_spans"][0]["locator"]["page_number"] == 8
    assert "exact_quote" not in source["evidence_spans"][0]["locator"]
