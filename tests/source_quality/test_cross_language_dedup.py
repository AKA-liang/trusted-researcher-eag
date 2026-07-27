from uuid import uuid4

from trusted_researcher.source_quality.cross_language_dedup import (
    CrossLanguageDecision,
    CrossLanguageDecisionBatch,
    CrossLanguageDocument,
    build_cross_language_candidates,
    validated_relation_plans,
)


def test_hard_anchors_only_create_candidates_and_never_merge_by_themselves() -> None:
    left_id = uuid4()
    right_id = uuid4()
    candidates = build_cross_language_candidates(
        [
            CrossLanguageDocument(
                source_id=left_id,
                language="ko",
                title="SK hynix 2026 results",
                url="https://example.kr/a",
                text="SK hynix announced revenue 12.5 trillion on 2026-07-20.",
            ),
            CrossLanguageDocument(
                source_id=right_id,
                language="en",
                title="SK hynix 2026 results",
                url="https://example.com/a",
                text="On 2026-07-20, SK hynix reported revenue of 12.5 trillion.",
            ),
        ]
    )
    assert len(candidates) == 1
    assert "2026-07-20" in candidates[0].shared_anchors


def test_only_strict_translation_decision_merges_independence() -> None:
    left_id = uuid4()
    right_id = uuid4()
    relation = validated_relation_plans(
        CrossLanguageDecisionBatch(
            decisions=[
                CrossLanguageDecision(
                    left_source_id=left_id,
                    right_source_id=right_id,
                    relation="translation_duplicate",
                    confidence=0.95,
                    facts_match=True,
                    numbers_match=True,
                    temporal_scope_match=True,
                    negation_match=True,
                    qualifications_match=False,
                    shared_facts=["same revenue"],
                    rationale="One qualification is absent.",
                )
            ]
        ),
        candidate_pairs={(left_id, right_id)},
    )[0]
    assert relation.relation_type == "cross_language_partial_overlap"
    assert relation.review_status == "pending"

    strict = validated_relation_plans(
        CrossLanguageDecisionBatch(
            decisions=[
                CrossLanguageDecision(
                    left_source_id=left_id,
                    right_source_id=right_id,
                    relation="translation_duplicate",
                    confidence=0.95,
                    facts_match=True,
                    numbers_match=True,
                    temporal_scope_match=True,
                    negation_match=True,
                    qualifications_match=True,
                    shared_facts=["same revenue"],
                    rationale="All material scopes match.",
                )
            ]
        ),
        candidate_pairs={(left_id, right_id)},
    )[0]
    assert strict.relation_type == "translation_duplicate"
    assert strict.review_status == "confirmed"
