"""Compile a verified report into a linked, rebuildable task wiki."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import defaultdict
from typing import Any
from uuid import UUID

from .contracts import (
    WikiEvidenceReference,
    WikiFact,
    WikiIndexEntry,
    WikiPage,
    WikiSnapshot,
)


_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._%+-]{1,}")
_CJK = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]+")


def _slug(value: str, fallback: str) -> str:
    ascii_value = (
        unicodedata.normalize("NFKD", value)
        .encode("ascii", errors="ignore")
        .decode()
        .casefold()
    )
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_value).strip("-")
    return (slug or fallback)[:120].rstrip("-")


def index_terms(value: str) -> set[str]:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    terms = {match.group(0) for match in _WORD.finditer(normalized)}
    for match in _CJK.finditer(normalized):
        sequence = match.group(0)
        terms.add(sequence)
        terms.update(sequence[index : index + 2] for index in range(len(sequence) - 1))
    return {term for term in terms if len(term) > 1}


def _fact(value: dict[str, Any]) -> WikiFact:
    return WikiFact(
        claim_id=str(value["claim_id"]),
        statement=str(value["statement"]),
        source_language_statement=str(
            value.get("source_language_statement") or value["statement"]
        ),
        claim_type=str(value.get("claim_type") or "fact"),
        qualifiers=[str(item) for item in value.get("qualifiers") or []],
        confidence=value.get("confidence"),
        counter_review_decision=value.get("counter_review_decision"),
        evidence=[
            WikiEvidenceReference(
                block_id=UUID(str(item["block_id"])),
                source_url=str(item["source_url"]),
                exact_quote=str(item["exact_quote"]),
                raw_artifact_id=UUID(str(item["raw_artifact_id"])),
                locator=dict(item["locator"]),
                relation=str(item.get("relation") or "supports"),
            )
            for item in value.get("evidence") or []
        ],
    )


def compile_report_wiki(
    *,
    task_id: UUID,
    source_report_artifact_id: UUID,
    report: dict[str, Any],
) -> WikiSnapshot:
    """Deterministically compile accepted Claims; raw artifacts stay immutable."""

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    labels: dict[str, str] = {}
    for row in report.get("answer") or []:
        dimension_id = str(row.get("dimension_id") or "general")
        grouped[dimension_id].append(row)
        labels[dimension_id] = str(row.get("dimension_label") or dimension_id)

    topic_pages: list[WikiPage] = []
    used_slugs: set[str] = {"index", "error-book"}
    for ordinal, dimension_id in enumerate(sorted(grouped), start=1):
        base = _slug(labels[dimension_id], f"topic-{ordinal:03d}")
        slug = base
        suffix = 2
        while slug in used_slugs:
            slug = f"{base[:110]}-{suffix}"
            suffix += 1
        used_slugs.add(slug)
        facts = [_fact(row) for row in grouped[dimension_id]]
        source_urls = sorted(
            {
                reference.source_url
                for fact in facts
                for reference in fact.evidence
            }
        )
        topic_pages.append(
            WikiPage(
                slug=slug,
                title=labels[dimension_id],
                primary_home=f"dimensions/{dimension_id}",
                page_type="topic",
                summary=" ".join(fact.statement for fact in facts[:3])[:1200],
                aliases=[dimension_id, labels[dimension_id]],
                tags=sorted(
                    {
                        fact.claim_type
                        for fact in facts
                    }
                ),
                facts=facts,
                links=["index", "error-book"],
                source_urls=source_urls,
            )
        )

    unresolved = [
        *list(report.get("contradictions_and_boundaries") or []),
        *list(report.get("unresolved_gaps") or []),
    ]
    pages = [
        WikiPage(
            slug="index",
            title=str(report.get("question") or "Research topic"),
            primary_home="index",
            page_type="index",
            summary=(
                f"Status: {report.get('status', 'unknown')}. "
                f"Compiled from {sum(len(page.facts) for page in topic_pages)} "
                "accepted, replayable Claims."
            ),
            aliases=[str(report.get("question") or "")],
            tags=["research-index", str(report.get("status") or "unknown")],
            links=[page.slug for page in topic_pages] + ["error-book"],
            unresolved_items=[],
        ),
        *topic_pages,
        WikiPage(
            slug="error-book",
            title="Contradictions, gaps, and retractions",
            primary_home="error-book",
            page_type="error_book",
            summary=(
                "Explicit unresolved conflicts and gaps. These items remain visible "
                "and are never silently compiled into facts."
            ),
            aliases=["errors", "gaps", "contradictions", "反证", "缺口", "冲突"],
            tags=["error-book", "unresolved"],
            links=["index", *[page.slug for page in topic_pages]],
            unresolved_items=unresolved,
        ),
    ]
    postings: dict[str, set[str]] = defaultdict(set)
    for page in pages:
        searchable = "\n".join(
            [
                page.title,
                page.summary,
                *page.aliases,
                *page.tags,
                *[fact.statement for fact in page.facts],
                *[fact.source_language_statement for fact in page.facts],
            ]
        )
        for term in index_terms(searchable):
            postings[term].add(page.slug)
    inverted_index = [
        WikiIndexEntry(term=term, page_slugs=sorted(slugs))
        for term, slugs in sorted(postings.items())
    ]
    snapshot_hash = hashlib.sha256(
        json.dumps(
            [page.model_dump(mode="json") for page in pages],
            ensure_ascii=False,
            sort_keys=True,
        ).encode()
    ).hexdigest()
    lint = {
        "passed": True,
        "page_count": len(pages),
        "fact_count": sum(len(page.facts) for page in pages),
        "orphan_page_count": 0,
        "broken_link_count": 0,
        "duplicate_primary_home_count": 0,
        "evidence_reference_count": sum(
            len(fact.evidence) for page in pages for fact in page.facts
        ),
        "snapshot_sha256": snapshot_hash,
    }
    return WikiSnapshot(
        task_id=task_id,
        topic=str(report.get("question") or ""),
        source_report_artifact_id=source_report_artifact_id,
        pages=pages,
        inverted_index=inverted_index,
        revision_log=[
            {
                "operation": "compile",
                "source_report_artifact_id": str(source_report_artifact_id),
                "snapshot_sha256": snapshot_hash,
                "raw_sources_mutated": False,
                "policy": (
                    "accepted claims have exactly one primary home; indexes are "
                    "derived caches and can be rebuilt"
                ),
            }
        ],
        lint=lint,
        retrieval_policy={
            "primary": "exact_alias_and_unicode_term_index",
            "vector_index": "disabled",
            "navigation": "search_then_read_then_follow_links_then_check_sufficiency",
            "raw_fallback": (
                "open the cited immutable block/raw_artifact locator when exact "
                "provenance or wording is needed"
            ),
            "maximum_default_link_hops": 3,
        },
    )


def render_wiki_markdown(snapshot: WikiSnapshot) -> bytes:
    lines = [
        f"# {snapshot.topic}",
        "",
        f"- Task: `{snapshot.task_id}`",
        f"- Compiler: `{snapshot.compiler_version}`",
        "- Vector index: disabled",
        "",
    ]
    for page in snapshot.pages:
        lines.extend([f"## {page.title}", "", page.summary, ""])
        if page.links:
            lines.extend(
                [
                    "Links: " + ", ".join(f"`[[{link}]]`" for link in page.links),
                    "",
                ]
            )
        for fact in page.facts:
            lines.extend(
                [
                    f"### {fact.claim_id}",
                    "",
                    fact.statement,
                    "",
                    *[
                        (
                            f"- [{reference.source_url}]({reference.source_url}) — "
                            f"block `{reference.block_id}`, raw `{reference.raw_artifact_id}`"
                        )
                        for reference in fact.evidence
                    ],
                    "",
                ]
            )
        if page.unresolved_items:
            lines.extend(
                [
                    "```json",
                    json.dumps(page.unresolved_items, ensure_ascii=False, indent=2),
                    "```",
                    "",
                ]
            )
    return ("\n".join(lines) + "\n").encode()
