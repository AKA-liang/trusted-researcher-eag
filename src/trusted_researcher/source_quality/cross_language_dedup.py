"""Bounded candidate generation and strict adjudication for translated duplicates.

Lexical fingerprints intentionally do not merge documents across languages.
This module first uses shared hard anchors to keep the candidate set small, then
accepts an LLM decision only when it explicitly confirms matching facts,
numbers, temporal scope, negation, and qualifications.
"""

from __future__ import annotations

import re
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .graph import SourceRelationPlan


_NUMBER = re.compile(r"(?<!\w)[+-]?\d[\d,.:/%-]{1,}(?!\w)")
_LATIN_ANCHOR = re.compile(r"\b[A-Z][A-Za-z0-9&.+-]{2,}\b")


class CrossLanguageDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: UUID
    language: str
    title: str = ""
    url: str
    text: str


class CrossLanguageCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    left_source_id: UUID
    right_source_id: UUID
    shared_anchors: list[str]
    left_language: str
    right_language: str
    left_title: str
    right_title: str
    left_excerpt: str
    right_excerpt: str


class CrossLanguageDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    left_source_id: UUID
    right_source_id: UUID
    relation: Literal[
        "translation_duplicate", "partial_overlap", "distinct", "uncertain"
    ]
    confidence: float = Field(ge=0, le=1)
    facts_match: bool
    numbers_match: bool
    temporal_scope_match: bool
    negation_match: bool
    qualifications_match: bool
    shared_facts: list[str] = Field(default_factory=list, max_length=12)
    rationale: str = Field(max_length=1200)

    @field_validator("shared_facts")
    @classmethod
    def clean_shared_facts(cls, values: list[str]) -> list[str]:
        return [value.strip()[:300] for value in values if value.strip()]


class CrossLanguageDecisionBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decisions: list[CrossLanguageDecision] = Field(default_factory=list)


def _language_family(value: str) -> str:
    return value.casefold().replace("_", "-").split("-", 1)[0]


def _anchors(value: str) -> set[str]:
    numbers = {
        match.group(0).strip(".,:").casefold()
        for match in _NUMBER.finditer(value)
        if len(match.group(0).strip(".,:")) >= 2
    }
    entities = {
        match.group(0).casefold()
        for match in _LATIN_ANCHOR.finditer(value)
        if match.group(0).casefold() not in {"http", "https", "www"}
    }
    return numbers | entities


def build_cross_language_candidates(
    documents: list[CrossLanguageDocument],
    *,
    maximum_candidates: int = 20,
    maximum_excerpt_characters: int = 6000,
) -> list[CrossLanguageCandidate]:
    """Prefilter pairs using auditable anchors; never merges on this score alone."""

    ranked: list[tuple[int, CrossLanguageCandidate]] = []
    anchor_sets = {
        document.source_id: _anchors(f"{document.title}\n{document.text}")
        for document in documents
    }
    for index, left in enumerate(documents):
        left_family = _language_family(left.language)
        if not left_family or left_family == "und":
            continue
        for right in documents[index + 1 :]:
            right_family = _language_family(right.language)
            if not right_family or right_family in {"und", left_family}:
                continue
            shared = sorted(anchor_sets[left.source_id] & anchor_sets[right.source_id])
            shared_numbers = [value for value in shared if any(char.isdigit() for char in value)]
            # Two hard anchors, including a number/date/percentage, is a lead.
            # It is deliberately not evidence that two pages are duplicates.
            if len(shared) < 2 or not shared_numbers:
                continue
            candidate = CrossLanguageCandidate(
                left_source_id=left.source_id,
                right_source_id=right.source_id,
                shared_anchors=shared[:40],
                left_language=left.language,
                right_language=right.language,
                left_title=left.title[:500],
                right_title=right.title[:500],
                left_excerpt=left.text[:maximum_excerpt_characters],
                right_excerpt=right.text[:maximum_excerpt_characters],
            )
            ranked.append((len(shared_numbers) * 10 + len(shared), candidate))
    ranked.sort(
        key=lambda item: (
            -item[0],
            str(item[1].left_source_id),
            str(item[1].right_source_id),
        )
    )
    return [item[1] for item in ranked[:maximum_candidates]]


def validated_relation_plans(
    batch: CrossLanguageDecisionBatch,
    *,
    candidate_pairs: set[tuple[UUID, UUID]],
    minimum_duplicate_confidence: float = 0.9,
) -> list[SourceRelationPlan]:
    """Convert decisions to graph edges; only strict duplicates affect independence."""

    relations: list[SourceRelationPlan] = []
    for decision in batch.decisions:
        pair = (decision.left_source_id, decision.right_source_id)
        reverse = (decision.right_source_id, decision.left_source_id)
        if pair not in candidate_pairs and reverse not in candidate_pairs:
            continue
        strict = (
            decision.relation == "translation_duplicate"
            and decision.confidence >= minimum_duplicate_confidence
            and decision.facts_match
            and decision.numbers_match
            and decision.temporal_scope_match
            and decision.negation_match
            and decision.qualifications_match
        )
        relation_type = (
            "translation_duplicate"
            if strict
            else "cross_language_partial_overlap"
            if decision.relation in {"translation_duplicate", "partial_overlap"}
            else "cross_language_distinct"
        )
        relations.append(
            SourceRelationPlan(
                from_source_id=decision.right_source_id,
                to_source_id=decision.left_source_id,
                relation_type=relation_type,
                confidence=decision.confidence,
                method="llm_cross_language_adjudication",
                reasons=[
                    f"facts_match={decision.facts_match}",
                    f"numbers_match={decision.numbers_match}",
                    f"temporal_scope_match={decision.temporal_scope_match}",
                    f"negation_match={decision.negation_match}",
                    f"qualifications_match={decision.qualifications_match}",
                    *[f"shared_fact:{value}" for value in decision.shared_facts[:5]],
                    f"rationale:{decision.rationale[:500]}",
                ],
                review_status="confirmed" if strict else "pending",
            )
        )
    return relations


def decision_input(candidates: list[CrossLanguageCandidate]) -> dict[str, Any]:
    return {
        "schema_version": "0.1.0",
        "instruction": (
            "Judge semantic identity, not topical similarity. translation_duplicate means "
            "the pages communicate materially the same factual report in different languages."
        ),
        "candidates": [candidate.model_dump(mode="json") for candidate in candidates],
    }
