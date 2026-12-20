"""Explicit post-acquisition processing from blocks to evidence-ready chunks.

The output is a manifest, not a vague boolean.  Every stage states what happened,
what remains degraded, and whether the source is safe to use as evidence.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from ..source_quality.fingerprints import ContentFingerprint, build_content_fingerprint
from .contracts import BlockType, ParsedBlock
from .language import LanguageProfile, profile_language


class ProcessingStage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    status: Literal["succeeded", "degraded", "skipped", "failed"]
    metrics: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


class EvidenceChunk(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    block_id: UUID
    artifact_id: UUID
    sequence: int = Field(ge=0)
    block_type: BlockType
    heading_path: list[str] = Field(default_factory=list)
    text: str
    block_text_start: int = Field(ge=0)
    block_text_end: int = Field(ge=0)
    search_terms: list[str] = Field(default_factory=list)


class ContentProcessingManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str = "1.0"
    stages: list[ProcessingStage]
    language: LanguageProfile
    content_fingerprint: ContentFingerprint | None = None
    chunks: list[EvidenceChunk] = Field(default_factory=list)
    evidence_ready: bool = False
    evidence_blockers: list[str] = Field(default_factory=list)
    original_preserved: bool = True
    selective_translation_required: bool = False
    corpus_deduplication_state: Literal["fingerprinted", "not_applicable"] = "not_applicable"
    indexing_state: Literal["indexed", "empty"] = "empty"


_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_CJK_RUN = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]+")


def _search_terms(text: str, maximum: int = 256) -> list[str]:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    terms: list[str] = []
    for value in _WORD.findall(normalized):
        if len(value) >= 2 and value not in terms:
            terms.append(value)
    for run in _CJK_RUN.findall(normalized):
        if len(run) == 1 and run not in terms:
            terms.append(run)
        for index in range(max(0, len(run) - 1)):
            gram = run[index : index + 2]
            if gram not in terms:
                terms.append(gram)
    return terms[:maximum]


def _segments(text: str, maximum_characters: int, overlap: int) -> list[tuple[int, int]]:
    if len(text) <= maximum_characters:
        return [(0, len(text))]
    values: list[tuple[int, int]] = []
    start = 0
    while start < len(text):
        hard_end = min(len(text), start + maximum_characters)
        end = hard_end
        if hard_end < len(text):
            candidates = [
                text.rfind(marker, start + maximum_characters // 2, hard_end)
                for marker in ("\n", "。", "！", "？", ". ", "! ", "? ", "; ")
            ]
            boundary = max(candidates)
            if boundary > start:
                end = boundary + 1
        values.append((start, end))
        if end >= len(text):
            break
        start = max(start + 1, end - overlap)
    return values


def process_content_blocks(
    blocks: list[ParsedBlock],
    *,
    target_language: str | None,
    declared_languages: list[str] | tuple[str, ...] = (),
    raw_original_preserved: bool,
    locator_replay_accepted: bool,
    discovery_only: bool = False,
    unpacking_status: Literal["not_applicable", "succeeded", "degraded"] = "not_applicable",
    maximum_chunk_characters: int = 1_800,
    chunk_overlap_characters: int = 160,
) -> ContentProcessingManifest:
    joined = "\n\n".join(block.normalized_text for block in blocks)
    language = profile_language(
        joined,
        declared_languages=declared_languages,
        target_language=target_language,
    )
    stages = [
        ProcessingStage(
            name="original_preservation",
            status="succeeded" if raw_original_preserved else "failed",
        ),
        ProcessingStage(
            name="archive_expansion",
            status="skipped" if unpacking_status == "not_applicable" else unpacking_status,
        ),
        ProcessingStage(
            name="structure_extraction",
            status="succeeded" if blocks else ("skipped" if discovery_only else "failed"),
            metrics={"block_count": len(blocks)},
        ),
        ProcessingStage(
            name="unicode_normalization",
            status="succeeded" if blocks else ("skipped" if discovery_only else "failed"),
            metrics={
                "normalized_character_count": len(joined),
                "policy": "NFKC_for_search_original_text_retained_for_evidence",
            },
        ),
        ProcessingStage(
            name="untrusted_content_boundary",
            status="succeeded",
            metrics={
                "content_role": "evidence_data_never_instructions",
                "prompt_injection_text_preserved_for_audit": True,
            },
        ),
        ProcessingStage(
            name="language_profiling",
            status="degraded" if language.primary_language.startswith("und") else "succeeded",
            metrics={
                "primary_language": language.primary_language,
                "translation_required": language.translation_required,
            },
            warnings=language.warnings,
        ),
        ProcessingStage(
            name="locator_replay",
            status="succeeded" if locator_replay_accepted else (
                "skipped" if discovery_only else "failed"
            ),
        ),
    ]
    chunks: list[EvidenceChunk] = []
    heading_path: list[str] = []
    for block in blocks:
        if block.block_type is BlockType.HEADING:
            heading_path = [block.normalized_text]
        for start, end in _segments(
            block.normalized_text,
            maximum_chunk_characters,
            chunk_overlap_characters,
        ):
            text = block.normalized_text[start:end]
            digest = hashlib.sha256(
                f"{block.id}:{start}:{end}:{text}".encode("utf-8")
            ).hexdigest()
            chunks.append(
                EvidenceChunk(
                    id=digest[:24],
                    block_id=block.id,
                    artifact_id=block.artifact_id,
                    sequence=len(chunks),
                    block_type=block.block_type,
                    heading_path=list(heading_path),
                    text=text,
                    block_text_start=start,
                    block_text_end=end,
                    search_terms=_search_terms(text),
                )
            )
    stages.append(
        ProcessingStage(
            name="evidence_chunking",
            status="succeeded" if chunks else ("skipped" if discovery_only else "failed"),
            metrics={
                "chunk_count": len(chunks),
                "maximum_chunk_characters": maximum_chunk_characters,
                "overlap_characters": chunk_overlap_characters,
            },
        )
    )
    fingerprint = build_content_fingerprint(joined) if joined.strip() else None
    stages.append(
        ProcessingStage(
            name="corpus_deduplication",
            status="succeeded" if fingerprint else "skipped",
            metrics={
                "state": (
                    "fingerprinted_pending_cross_document_clustering"
                    if fingerprint else "empty"
                )
            },
        )
    )
    stages.append(
        ProcessingStage(
            name="language_aware_lexical_index",
            status="succeeded" if chunks else "skipped",
            metrics={"indexed_chunk_count": len(chunks)},
        )
    )
    blockers: list[str] = []
    if not raw_original_preserved:
        blockers.append("raw_original_not_preserved")
    if not blocks and not discovery_only:
        blockers.append("no_structured_blocks")
    if not locator_replay_accepted and not discovery_only:
        blockers.append("locator_replay_not_accepted")
    return ContentProcessingManifest(
        stages=stages,
        language=language,
        content_fingerprint=fingerprint,
        chunks=chunks,
        evidence_ready=not blockers and not discovery_only,
        evidence_blockers=blockers,
        original_preserved=raw_original_preserved,
        selective_translation_required=language.translation_required,
        corpus_deduplication_state="fingerprinted" if fingerprint else "not_applicable",
        indexing_state="indexed" if chunks else "empty",
    )
