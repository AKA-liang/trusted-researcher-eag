"""Strict contracts for a rebuildable, vector-free research wiki."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class WikiEvidenceReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    block_id: UUID
    source_url: str
    exact_quote: str
    raw_artifact_id: UUID
    locator: dict[str, Any]
    relation: str


class WikiFact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claim_id: str
    statement: str
    source_language_statement: str
    claim_type: str
    qualifiers: list[str] = Field(default_factory=list)
    confidence: str | None = None
    counter_review_decision: str | None = None
    evidence: list[WikiEvidenceReference] = Field(min_length=1)


class WikiPage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,119}$")
    title: str
    primary_home: str
    page_type: Literal["index", "topic", "error_book"]
    summary: str
    aliases: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    facts: list[WikiFact] = Field(default_factory=list)
    links: list[str] = Field(default_factory=list)
    unresolved_items: list[dict[str, Any]] = Field(default_factory=list)
    source_urls: list[str] = Field(default_factory=list)


class WikiIndexEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    term: str
    page_slugs: list[str]


class WikiSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.1.0"] = "0.1.0"
    compiler_version: Literal["task-wiki-0.1.0"] = "task-wiki-0.1.0"
    task_id: UUID
    topic: str
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    source_report_artifact_id: UUID
    pages: list[WikiPage]
    inverted_index: list[WikiIndexEntry]
    revision_log: list[dict[str, Any]]
    lint: dict[str, Any]
    retrieval_policy: dict[str, Any]

    @model_validator(mode="after")
    def validate_graph(self) -> "WikiSnapshot":
        slugs = [page.slug for page in self.pages]
        if len(slugs) != len(set(slugs)):
            raise ValueError("wiki page slugs must be unique")
        known = set(slugs)
        for page in self.pages:
            missing = set(page.links) - known
            if missing:
                raise ValueError(f"{page.slug} links to missing pages: {sorted(missing)}")
        claim_homes: dict[str, str] = {}
        for page in self.pages:
            for fact in page.facts:
                if fact.claim_id in claim_homes:
                    raise ValueError(
                        f"claim {fact.claim_id} has multiple primary homes"
                    )
                claim_homes[fact.claim_id] = page.slug
        return self
