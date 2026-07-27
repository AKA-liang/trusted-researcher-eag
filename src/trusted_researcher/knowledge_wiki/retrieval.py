"""Vector-free search/read/follow/sufficiency operations for agent navigation."""

from __future__ import annotations

import math
from collections import Counter, deque
from typing import Any

from .compiler import index_terms
from .contracts import WikiPage, WikiSnapshot


def search_wiki(
    snapshot: WikiSnapshot,
    query: str,
    *,
    limit: int = 8,
) -> list[dict[str, Any]]:
    terms = index_terms(query)
    if not terms:
        return []
    postings = {entry.term: set(entry.page_slugs) for entry in snapshot.inverted_index}
    pages = {page.slug: page for page in snapshot.pages}
    page_count = max(1, len(pages))
    scores: Counter[str] = Counter()
    matched: dict[str, set[str]] = {}
    for term in terms:
        slugs = postings.get(term, set())
        weight = math.log(1 + page_count / max(1, len(slugs)))
        for slug in slugs:
            scores[slug] += weight
            matched.setdefault(slug, set()).add(term)
    for page in snapshot.pages:
        aliases = {value.casefold() for value in page.aliases}
        if query.casefold().strip() in aliases:
            scores[page.slug] += 10
    return [
        {
            "slug": slug,
            "title": pages[slug].title,
            "summary": pages[slug].summary,
            "score": round(score, 6),
            "matched_terms": sorted(matched.get(slug, set())),
            "fact_count": len(pages[slug].facts),
        }
        for slug, score in sorted(
            scores.items(),
            key=lambda item: (-item[1], item[0]),
        )[:limit]
    ]


def follow_wiki_links(
    snapshot: WikiSnapshot,
    seed_slugs: list[str],
    *,
    maximum_hops: int = 3,
    maximum_pages: int = 20,
) -> list[WikiPage]:
    pages = {page.slug: page for page in snapshot.pages}
    queue = deque((slug, 0) for slug in seed_slugs if slug in pages)
    seen: set[str] = set()
    result: list[WikiPage] = []
    while queue and len(result) < maximum_pages:
        slug, hop = queue.popleft()
        if slug in seen:
            continue
        seen.add(slug)
        page = pages[slug]
        result.append(page)
        if hop >= maximum_hops:
            continue
        queue.extend((linked, hop + 1) for linked in page.links if linked not in seen)
    return result


def assess_wiki_sufficiency(
    pages: list[WikiPage],
    *,
    require_independent_evidence: bool = True,
    require_adversarial_review: bool = True,
) -> dict[str, Any]:
    facts = [fact for page in pages for fact in page.facts]
    source_urls = {
        reference.source_url for fact in facts for reference in fact.evidence
    }
    missing: list[str] = []
    if not facts:
        missing.append("no_verified_fact")
    if require_independent_evidence and len(source_urls) < 2:
        missing.append("independent_cross_source_support_not_visible")
    if require_adversarial_review and any(
        fact.counter_review_decision not in {"uphold", "qualify", "refute"}
        for fact in facts
    ):
        missing.append("adversarial_review_incomplete")
    raw_replay_ready = all(
        reference.raw_artifact_id and reference.block_id and reference.locator
        for fact in facts
        for reference in fact.evidence
    )
    if facts and not raw_replay_ready:
        missing.append("raw_locator_fallback_incomplete")
    return {
        "sufficient": not missing,
        "missing": missing,
        "fact_count": len(facts),
        "distinct_source_url_count": len(source_urls),
        "raw_locator_fallback_ready": raw_replay_ready,
        "next_action": (
            "answer_from_wiki_with_raw_citations"
            if not missing
            else "follow_more_links_or_fallback_to_raw_sources"
        ),
    }
