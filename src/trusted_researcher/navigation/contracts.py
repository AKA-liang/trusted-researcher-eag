"""Strict contracts for task-scoped research navigation."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator
from uuid import UUID


class TopicSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    terms: list[str] = Field(min_length=1)
    claim_ids: list[str] = Field(default_factory=list)

    @field_validator("terms", "claim_ids")
    @classmethod
    def unique_values(cls, values: list[str]) -> list[str]:
        return list(dict.fromkeys(item.strip() for item in values if item.strip()))


class VersionPair(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    older_url: str = Field(min_length=1)
    newer_url: str = Field(min_length=1)


class ResearchNavigationSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = "0.1.0"
    id: str = Field(min_length=1)
    task_id: UUID
    as_of: str
    seed_urls: list[str] = Field(default_factory=list)
    subject_domains: set[str] = Field(default_factory=set)
    upstream_domains: set[str] = Field(default_factory=set)
    topics: list[TopicSpec] = Field(min_length=1)
    version_pairs: list[VersionPair] = Field(default_factory=list)
    max_matches_per_topic: int = Field(default=12, ge=1, le=100)
    max_selected_blocks: int = Field(default=36, ge=1, le=200)
    max_followup_leads: int = Field(default=100, ge=1, le=1000)

    @field_validator("subject_domains", "upstream_domains")
    @classmethod
    def normalize_domains(cls, values: set[str]) -> set[str]:
        return {item.strip().lower().rstrip(".") for item in values if item.strip()}
