from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import pytest
from pydantic import ValidationError

from trusted_researcher.counterevidence.contracts import (
    AttemptStatus,
    ClaimResearchTarget,
    CounterevidenceAttempt,
    CounterevidenceDimension,
    CounterevidencePlan,
    CounterevidenceQuery,
    QueryStrategy,
    VerificationLevel,
)
from trusted_researcher.counterevidence.evaluation import _provider_coverage
from trusted_researcher.counterevidence.review import _block_index
from trusted_researcher.counterevidence.reanchoring import (
    build_reanchoring_report,
    match_evidence_reference,
)
from trusted_researcher.counterevidence.prioritization import build_fetch_manifest


TASK_ID = UUID("00000000-0000-0000-0000-000000000001")


def _target(dimension: CounterevidenceDimension, suffix: str) -> ClaimResearchTarget:
    return ClaimResearchTarget(
        claim_external_id=f"C-{suffix}",
        statement=f"Claim for {dimension.value}",
        dimension=dimension,
        verification_level=VerificationLevel.UNKNOWN,
        expected_source_types=["primary"],
    )


def _complete_plan() -> CounterevidencePlan:
    targets = [_target(dimension, str(index)) for index, dimension in enumerate(CounterevidenceDimension)]
    queries = [
        CounterevidenceQuery(
            id=f"Q-{dimension.value}-{strategy.value}",
            claim_ids=[target.claim_external_id],
            dimension=dimension,
            strategy=strategy,
            text=f"Find {strategy.value} for {dimension.value}",
        )
        for target in targets
        for dimension in [target.dimension]
        for strategy in QueryStrategy
    ]
    return CounterevidencePlan(
        id="complete-plan",
        task_id=TASK_ID,
        as_of="2026-07-20",
        targets=targets,
        queries=queries,
    )


def test_plan_requires_all_four_strategies_for_every_dimension() -> None:
    plan = _complete_plan()
    payload = plan.model_dump(mode="json")
    payload["queries"] = payload["queries"][:-1]
    with pytest.raises(ValidationError, match="strategy mismatch"):
        CounterevidencePlan.model_validate(payload)


def test_plan_rejects_unknown_claim_reference() -> None:
    plan = _complete_plan()
    payload = plan.model_dump(mode="json")
    payload["queries"][0]["claim_ids"] = ["C-DOES-NOT-EXIST"]
    with pytest.raises(ValidationError, match="unknown claim"):
        CounterevidencePlan.model_validate(payload)


def test_failed_attempt_requires_error_code() -> None:
    now = datetime.now(UTC)
    with pytest.raises(ValidationError, match="error_code"):
        CounterevidenceAttempt(
            query_id="Q1",
            provider="exa",
            started_at=now,
            finished_at=now,
            status=AttemptStatus.FAILED,
        )


def test_exact_reanchoring_uses_current_block_and_never_old_id() -> None:
    reference = {
        "block_id": "old-block",
        "source_url": "https://example.com/policy",
        "exact_quote": "The exact current policy.",
        "locator": {"kind": "html_dom", "xpath": "/html/body/p", "tag": "p"},
    }
    current = {
        "id": "new-block",
        "source_url": "https://example.com/policy",
        "artifact_id": str(TASK_ID),
        "text": "The exact current policy.",
        "locator": {"kind": "html_dom", "xpath": "/html/body/p", "tag": "p"},
    }
    match = match_evidence_reference(reference, [current])
    assert match["status"] == "matched"
    assert match["new_block_id"] == "new-block"
    assert match["old_block_id"] == "old-block"


def test_reanchoring_does_not_fuzzy_accept_changed_evidence() -> None:
    reference = {
        "block_id": "old-block",
        "source_url": "https://example.com/policy",
        "exact_quote": "We never retain prompts.",
        "locator": {"kind": "html_dom", "xpath": "/html/body/p", "tag": "p"},
    }
    current = {
        "id": "new-block",
        "source_url": "https://example.com/policy",
        "artifact_id": str(TASK_ID),
        "text": "We may retain prompts for abuse investigations.",
        "locator": {"kind": "html_dom", "xpath": "/html/body/p", "tag": "p"},
    }
    match = match_evidence_reference(reference, [current])
    assert match["status"] == "missing"


def test_reanchoring_rejects_same_quote_from_different_url() -> None:
    reference = {
        "block_id": "old-block",
        "source_url": "https://example.com/policy",
        "exact_quote": "Exact words.",
        "locator": {},
    }
    current = {
        "id": "new-block",
        "source_url": "https://other.example/policy",
        "artifact_id": str(TASK_ID),
        "text": "Exact words.",
        "locator": {},
    }
    assert match_evidence_reference(reference, [current])["status"] == "missing"


def test_report_counts_unique_shared_evidence_once() -> None:
    reference = {
        "block_id": "old-block",
        "source_url": "https://example.com/policy",
        "exact_quote": "Exact words.",
        "locator": {},
    }
    baseline = {
        "task_id": "old-task",
        "claims": [
            {"id": "C1", "evidence": [{**reference, "relation": "supports"}]},
            {"id": "C2", "evidence": [{**reference, "relation": "qualifies"}]},
        ],
    }
    current = {
        "id": "new-block",
        "source_url": "https://example.com/policy",
        "artifact_id": str(TASK_ID),
        "text": "Exact words.",
        "locator": {},
    }
    report = build_reanchoring_report(baseline, [current], TASK_ID)
    assert report["unique_evidence_reference_count"] == 1
    assert report["matched_count"] == 1
    assert len(report["mappings"][0]["relation_uses"]) == 2


def test_fetch_manifest_includes_subject_owned_primary_source() -> None:
    plan = _complete_plan()
    url = "https://cursor.com/docs/enterprise/privacy-and-data-governance"
    discovery = {
        "queries": [
            {
                "id": "Q-privacy_mode-direct_refutation",
                "dimension": "privacy_mode",
                "strategy": "direct_refutation",
                "providers": [
                    {
                        "provider": "exa",
                        "candidates": [
                            {
                                "url": url,
                                "title": "Privacy and data governance - Cursor",
                                "snippet": "Privacy Mode and data retention options",
                                "provider_rank": 1,
                            }
                        ],
                    }
                ],
            }
        ]
    }
    source = {
        "normalized_url": url,
        "registrable_domain": "cursor.com",
        "title": "Privacy and data governance - Cursor",
        "access_status": "discovered_only",
        "assessment": {
            "source_type": "official_product",
            "independence": "first_party",
            "timeliness": "current",
            "needs_review": False,
        },
        "discovery_metadata": {"query_intents": ["counterevidence_discovery"]},
        "independence_cluster_id": "cursor-official",
    }
    manifest = build_fetch_manifest(
        plan,
        {"counterevidence_candidates": [], "all_sources": [source]},
        discovery,
        per_dimension=1,
    )
    assert manifest["source_pool_count"] == 1
    assert manifest["selected_page_count"] == 1
    assert manifest["selected"][0]["url"] == url


def test_review_block_index_rejects_duplicate_ids() -> None:
    block = {"id": "same-block"}
    with pytest.raises(ValueError, match="not unique"):
        _block_index([[block], [block]])


def test_provider_coverage_requires_all_configured_attempts() -> None:
    plan = _complete_plan()
    discovery_queries = []
    for query in plan.queries:
        providers = [
            {"provider": provider, "status": "ok" if provider != "brave" else "failed"}
            for provider in query.providers
        ]
        discovery_queries.append({"id": query.id, "providers": providers})
    completed, successful, audit = _provider_coverage(plan, {"queries": discovery_queries})
    assert completed["price"] == {strategy.value for strategy in QueryStrategy}
    assert successful["price"] == {"exa", "bocha", "searxng"}
    assert all(item["all_configured_providers_attempted"] for item in audit.values())

    discovery_queries[0]["providers"] = discovery_queries[0]["providers"][:-1]
    completed, _, audit = _provider_coverage(plan, {"queries": discovery_queries})
    assert "direct_refutation" not in completed["price"]
    assert not audit[discovery_queries[0]["id"]]["all_configured_providers_attempted"]
