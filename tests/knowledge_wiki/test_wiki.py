from uuid import uuid4

from trusted_researcher.knowledge_wiki import (
    assess_wiki_sufficiency,
    compile_report_wiki,
    follow_wiki_links,
    search_wiki,
)


def _evidence(url: str) -> dict:
    return {
        "block_id": str(uuid4()),
        "source_url": url,
        "exact_quote": "The verified source sentence.",
        "relation": "supports",
        "raw_artifact_id": str(uuid4()),
        "locator": {"kind": "text_line", "start": 1, "end": 1},
    }


def test_report_compiles_to_single_home_linked_vector_free_wiki() -> None:
    task_id = uuid4()
    snapshot = compile_report_wiki(
        task_id=task_id,
        source_report_artifact_id=uuid4(),
        report={
            "question": "海力士股价波动与长鑫科技冲击",
            "status": "verified",
            "answer": [
                {
                    "claim_id": "F4-A001",
                    "dimension_id": "market-impact",
                    "dimension_label": "市场冲击",
                    "statement": "长鑫科技上市可能改变存储器竞争预期。",
                    "source_language_statement": "The listing may alter memory-market expectations.",
                    "claim_type": "forecast",
                    "qualifiers": ["scenario, not observed fact"],
                    "confidence": "moderate",
                    "counter_review_decision": "qualify",
                    "evidence": [
                        _evidence("https://official.example/filing"),
                        _evidence("https://independent.example/analysis"),
                    ],
                }
            ],
            "contradictions_and_boundaries": [{"claim_id": "F4-A001", "decision": "qualify"}],
            "unresolved_gaps": [],
        },
    )

    assert snapshot.retrieval_policy["vector_index"] == "disabled"
    assert snapshot.lint["passed"] is True
    homes = [
        page.slug
        for page in snapshot.pages
        for fact in page.facts
        if fact.claim_id == "F4-A001"
    ]
    assert len(homes) == 1
    assert snapshot.pages[0].slug == "index"
    assert any(page.slug == "error-book" for page in snapshot.pages)

    hits = search_wiki(snapshot, "长鑫科技 市场冲击")
    assert hits
    followed = follow_wiki_links(snapshot, [hits[0]["slug"]], maximum_hops=2)
    sufficiency = assess_wiki_sufficiency(followed)
    assert sufficiency["sufficient"] is True
    assert sufficiency["raw_locator_fallback_ready"] is True
