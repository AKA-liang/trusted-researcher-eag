"""Provider-neutral contracts for discovery, fetching, parsing, and evaluation."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator


class SourceIntent(StrEnum):
    OFFICIAL = "official"
    FILING = "filing"
    PAPER = "paper"
    NEWS = "news"
    COMMUNITY = "community"
    COUNTEREVIDENCE = "counterevidence"
    GENERAL = "general"


class AccessStatus(StrEnum):
    FETCHED = "fetched"
    BLOCKED = "blocked"
    PAYWALLED = "paywalled"
    ROBOTS_DENIED = "robots_denied"
    FAILED = "failed"


class RenderMode(StrEnum):
    HTTP = "http"
    BROWSER = "browser"
    SUPPLIED_FILE = "supplied_file"


class BlockType(StrEnum):
    HEADING = "heading"
    PARAGRAPH = "paragraph"
    LIST_ITEM = "list_item"
    QUOTE = "quote"
    CODE = "code"
    TABLE_ROW = "table_row"
    CAPTION = "caption"
    OTHER = "other"


class SearchQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    text: str = Field(min_length=1, max_length=400)
    language: str = Field(default="zh-CN", min_length=2)
    source_intent: SourceIntent = SourceIntent.GENERAL
    count: int = Field(default=10, ge=1, le=50)
    freshness: str | None = None
    country: str | None = None
    include_domains: list[str] = Field(default_factory=list)
    exclude_domains: list[str] = Field(default_factory=list)

    @field_validator("include_domains", "exclude_domains")
    @classmethod
    def normalize_domains(cls, values: list[str]) -> list[str]:
        return sorted({value.strip().lower().rstrip(".") for value in values if value.strip()})


class CandidateSource(BaseModel):
    """A discovery lead. Its snippet is never admissible as evidence."""

    model_config = ConfigDict(extra="forbid")

    id: UUID = Field(default_factory=uuid4)
    query_id: str
    provider: str
    provider_rank: int = Field(ge=1)
    url: str = Field(min_length=1)
    title: str = ""
    snippet: str = ""
    snippet_is_evidence: Literal[False] = False
    published_at_hint: str | None = None
    source_type_hint: str | None = None
    discovered_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    provider_metadata: dict[str, Any] = Field(default_factory=dict)


class SearchPage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str
    query: SearchQuery
    candidates: list[CandidateSource]
    request_id: str | None = None
    elapsed_ms: float = Field(ge=0)


class FetchArtifact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID = Field(default_factory=uuid4)
    requested_url: str
    final_url: str
    redirect_chain: list[str] = Field(default_factory=list)
    fetcher: str
    fetcher_version: str
    fetched_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    status_code: int | None = None
    content_type: str | None = None
    content_length: int | None = Field(default=None, ge=0)
    response_header_subset: dict[str, str] = Field(default_factory=dict)
    robots_decision: str | None = None
    access_status: AccessStatus
    render_mode: RenderMode
    raw_sha256: str | None = None
    raw_blob_ref: str | None = None
    dom_blob_ref: str | None = None
    screenshot_ref: str | None = None
    rights_metadata: dict[str, Any] = Field(default_factory=dict)
    error_code: str | None = None


class HTMLLocator(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["html_dom"] = "html_dom"
    artifact_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    xpath: str = Field(min_length=1)
    tag: str = Field(min_length=1)
    text_start: int = Field(ge=0)
    text_end: int = Field(ge=0)
    exact_quote: str
    prefix: str = ""
    suffix: str = ""


class TextLocator(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["text_offset"] = "text_offset"
    artifact_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    text_start: int = Field(ge=0)
    text_end: int = Field(ge=0)
    exact_quote: str
    prefix: str = ""
    suffix: str = ""


EvidenceLocator = Annotated[HTMLLocator | TextLocator, Field(discriminator="kind")]


class ParsedBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    source_id: str
    artifact_id: UUID
    parser: str
    parser_version: str
    block_type: BlockType
    text: str
    normalized_text: str
    text_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    parent_block_id: UUID | None = None
    sequence: int = Field(ge=0)
    locator: EvidenceLocator
