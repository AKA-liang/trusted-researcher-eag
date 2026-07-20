"""Navigate acquired pages like a research browser without promoting leads to evidence."""

from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from .contracts import ResearchNavigationSpec, TopicSpec
from ..acquisition.document_links import extract_document_links
from ..acquisition.urls import normalize_url
from ..environment import load_env_file
from ..source_quality.classification import registrable_domain
from ..task_store import TaskStore


_WORD = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]", re.IGNORECASE)
_CHANGE_TERMS = {
    "archive", "change", "changelog", "history", "release", "updated", "version",
    "2023", "2024", "2025", "2026", "变更", "历史", "版本", "更新",
}
_HIGH_VALUE_LINK_TERMS = {
    "audit", "compliance", "data", "docs", "dpa", "model", "policy", "pricing",
    "privacy", "report", "retention", "security", "soc", "terms", "trust", "zdr",
}
_LOW_VALUE_PATH = re.compile(
    r"/(login|signin|signup|careers|contact(?:-|/|$)|cookie|press|brand)(/|$)?", re.I
)


def _domain_matches(domain: str, expected: set[str]) -> bool:
    return any(domain == item or domain.endswith(f".{item}") for item in expected)


def _tokens(value: str) -> set[str]:
    return set(_WORD.findall(value.lower()))


def _topic_score(block: dict[str, Any], topic: TopicSpec, *, subject: bool, upstream: bool) -> tuple[float, list[str]]:
    text = block.get("normalized_text") or block.get("text", "")
    lowered = text.lower()
    text_tokens = _tokens(text)
    reasons: list[str] = []
    score = 0.0
    for term in topic.terms:
        normalized = term.strip().lower()
        if not normalized:
            continue
        if normalized in lowered:
            score += 4.0 + min(len(_tokens(normalized)), 3)
            reasons.append(f"phrase:{term}")
        else:
            term_tokens = _tokens(normalized)
            if term_tokens and term_tokens <= text_tokens:
                score += 2.0
                reasons.append(f"tokens:{term}")
    if not reasons:
        return 0.0, []
    if block.get("block_type") == "heading":
        score -= 2.0
    elif len(text) >= 80:
        score += 2.0
    if subject:
        score += 15.0
        reasons.append("subject_primary")
    elif upstream:
        score += 8.0
        reasons.append("recognized_upstream")
    return round(score, 3), reasons


def _pages(documents: list[list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    pages: dict[str, list[dict[str, Any]]] = {}
    for document in documents:
        if not document:
            continue
        try:
            url = normalize_url(document[0]["source_url"])
        except (KeyError, ValueError):
            continue
        pages[url] = sorted(document, key=lambda item: int(item.get("sequence", 0)))
    return pages


def _heading_context(blocks: list[dict[str, Any]], index: int) -> str | None:
    for position in range(index - 1, -1, -1):
        if blocks[position].get("block_type") == "heading":
            return blocks[position].get("text")
    return None


def _route_for(url: str, resource_type: str) -> str:
    path = urlsplit(url).path.lower()
    if resource_type == "pdf" or path.endswith(".pdf"):
        return "pdf_extract_and_render"
    if resource_type == "structured" or path.endswith((".json", ".jsonl")):
        return "safe_http_structured"
    return "safe_http_then_browser"


def _lead_relation(
    url: str,
    anchor_text: str,
    resource_type: str,
    *,
    canonical_url: str | None,
    subject_domains: set[str],
    upstream_domains: set[str],
) -> tuple[str, float, list[str]]:
    domain = registrable_domain(url)
    combined_tokens = _tokens(f"{url} {anchor_text}")
    reasons = []
    if canonical_url and url == canonical_url:
        return "canonical", 100.0, ["document_declared_canonical"]
    if resource_type == "pdf":
        reasons.append("pdf_document")
        base = 90.0
    elif _domain_matches(domain, upstream_domains):
        reasons.append("recognized_upstream_domain")
        base = 88.0
    elif _domain_matches(domain, subject_domains):
        reasons.append("subject_primary_domain")
        base = 82.0
    else:
        reasons.append("related_external_link")
        base = 55.0
    if combined_tokens & _CHANGE_TERMS:
        reasons.append("change_or_version_signal")
        return "change_history", base + 5.0, reasons
    if _domain_matches(domain, upstream_domains):
        return "upstream_primary", base, reasons
    if _domain_matches(domain, subject_domains):
        return "subject_primary", base, reasons
    return "related", base, reasons


def _compare_versions(
    pair: Any,
    pages: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    older_url = normalize_url(pair.older_url)
    newer_url = normalize_url(pair.newer_url)
    older = pages.get(older_url)
    newer = pages.get(newer_url)
    if not older or not newer:
        return {
            "id": pair.id,
            "older_url": older_url,
            "newer_url": newer_url,
            "status": "missing_snapshot",
            "older_available": bool(older),
            "newer_available": bool(newer),
        }
    older_by_hash = {item["text_sha256"]: item for item in older}
    newer_by_hash = {item["text_sha256"]: item for item in newer}
    common = set(older_by_hash) & set(newer_by_hash)
    removed = [older_by_hash[key] for key in sorted(set(older_by_hash) - common)]
    added = [newer_by_hash[key] for key in sorted(set(newer_by_hash) - common)]
    union_size = len(set(older_by_hash) | set(newer_by_hash))
    return {
        "id": pair.id,
        "older_url": older_url,
        "newer_url": newer_url,
        "status": "compared",
        "older_block_count": len(older),
        "newer_block_count": len(newer),
        "unchanged_block_count": len(common),
        "jaccard_block_similarity": round(len(common) / union_size, 6) if union_size else 1.0,
        "removed_blocks": [
            {"block_id": item["id"], "text": item["text"]} for item in removed[:20]
        ],
        "added_blocks": [
            {"block_id": item["id"], "text": item["text"]} for item in added[:20]
        ],
        "truncated": len(removed) > 20 or len(added) > 20,
    }


def build_navigation_report(
    spec: ResearchNavigationSpec,
    documents: list[list[dict[str, Any]]],
    fetched_documents: list[dict[str, Any]],
    raw_loader: Any,
) -> dict[str, Any]:
    pages = _pages(documents)
    matches_by_topic: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for url, blocks in pages.items():
        domain = registrable_domain(url)
        subject = _domain_matches(domain, spec.subject_domains)
        upstream = _domain_matches(domain, spec.upstream_domains)
        for index, block in enumerate(blocks):
            for topic in spec.topics:
                score, reasons = _topic_score(block, topic, subject=subject, upstream=upstream)
                if score <= 0:
                    continue
                matches_by_topic[topic.id].append(
                    {
                        "topic_id": topic.id,
                        "topic_label": topic.label,
                        "claim_ids": topic.claim_ids,
                        "source_url": url,
                        "registrable_domain": domain,
                        "source_role": (
                            "subject_primary" if subject else "upstream_primary" if upstream else "other"
                        ),
                        "block_id": block["id"],
                        "artifact_id": block["artifact_id"],
                        "block_type": block["block_type"],
                        "sequence": block["sequence"],
                        "heading_context": _heading_context(blocks, index),
                        "score": score,
                        "reasons": reasons,
                        "text": block["text"],
                        "locator": block["locator"],
                        "acquired_evidence_candidate": True,
                    }
                )
    topic_results = []
    for topic in spec.topics:
        ranked = sorted(
            matches_by_topic[topic.id],
            key=lambda item: (-item["score"], item["source_url"], item["sequence"]),
        )[: spec.max_matches_per_topic]
        topic_results.append(
            {
                "topic_id": topic.id,
                "label": topic.label,
                "claim_ids": topic.claim_ids,
                "terms": topic.terms,
                "match_count": len(ranked),
                "matches": ranked,
            }
        )

    selected_by_id: dict[str, dict[str, Any]] = {}
    per_topic_cursor = {result["topic_id"]: 0 for result in topic_results}
    while len(selected_by_id) < spec.max_selected_blocks:
        added = False
        for result in topic_results:
            matches = result["matches"]
            cursor = per_topic_cursor[result["topic_id"]]
            while cursor < len(matches):
                candidate = matches[cursor]
                cursor += 1
                if candidate["block_type"] == "heading" or len(candidate["text"]) < 40:
                    continue
                existing = selected_by_id.get(candidate["block_id"])
                if existing:
                    existing["topic_ids"] = sorted(
                        set(existing["topic_ids"]) | {candidate["topic_id"]}
                    )
                    existing["claim_ids"] = sorted(
                        set(existing["claim_ids"]) | set(candidate["claim_ids"])
                    )
                else:
                    selected_by_id[candidate["block_id"]] = {
                        **candidate,
                        "topic_ids": [candidate["topic_id"]],
                    }
                added = True
                break
            per_topic_cursor[result["topic_id"]] = cursor
            if len(selected_by_id) >= spec.max_selected_blocks:
                break
        if not added:
            break
    selected_blocks = sorted(
        selected_by_id.values(), key=lambda item: (-item["score"], item["source_url"], item["sequence"])
    )
    relevant_pages = {item["source_url"] for item in selected_blocks}
    relevant_pages.update(normalize_url(url) for url in spec.seed_urls)

    leads_by_url: dict[str, dict[str, Any]] = {}
    link_source_count = 0
    for metadata in fetched_documents:
        try:
            source_url = normalize_url(metadata["final_url"])
            if source_url not in relevant_pages:
                continue
            raw = raw_loader(UUID(str(metadata["raw_artifact_id"])))
            extracted = extract_document_links(
                raw,
                metadata.get("content_type", "application/octet-stream"),
                metadata["final_url"],
            )
        except (KeyError, TypeError, ValueError):
            continue
        link_source_count += 1
        topic_terms = {
            term.lower()
            for result in topic_results
            if any(match["source_url"] == source_url for match in result["matches"])
            for term in result["terms"]
        }
        for link in extracted["links"]:
            target = link["url"]
            path = urlsplit(target).path
            if _LOW_VALUE_PATH.search(path):
                continue
            relation, priority, reasons = _lead_relation(
                target,
                link["anchor_text"],
                link["resource_type"],
                canonical_url=extracted["canonical_url"],
                subject_domains=spec.subject_domains,
                upstream_domains=spec.upstream_domains,
            )
            relevance_tokens = _tokens(f"{target} {link['anchor_text']}")
            topic_relevant = any(_tokens(term) & relevance_tokens for term in topic_terms)
            if topic_relevant:
                priority += 8.0
                reasons.append("topic_term_overlap")
            high_value_link = bool(relevance_tokens & _HIGH_VALUE_LINK_TERMS)
            if relation == "related" and not topic_relevant:
                continue
            if relation in {"subject_primary", "upstream_primary", "change_history"} and not (
                topic_relevant or high_value_link
            ):
                continue
            row = {
                "url": target,
                "from_url": source_url,
                "anchor_text": link["anchor_text"],
                "rel": link["rel"],
                "relation": relation,
                "resource_type": link["resource_type"],
                "recommended_route": _route_for(target, link["resource_type"]),
                "already_fetched": target in pages,
                "priority": round(priority, 3),
                "reasons": reasons,
                "link_text_is_evidence": False,
            }
            existing = leads_by_url.get(target)
            if existing is None or row["priority"] > existing["priority"]:
                leads_by_url[target] = row
    leads = sorted(leads_by_url.values(), key=lambda item: (-item["priority"], item["url"]))[
        : spec.max_followup_leads
    ]
    version_comparisons = [_compare_versions(pair, pages) for pair in spec.version_pairs]
    return {
        "schema_version": "0.1.0",
        "navigation_id": spec.id,
        "task_id": str(spec.task_id),
        "as_of": spec.as_of,
        "page_count": len(pages),
        "topic_count": len(spec.topics),
        "topic_coverage_count": sum(result["match_count"] > 0 for result in topic_results),
        "topic_results": topic_results,
        "selected_block_count": len(selected_blocks),
        "selected_blocks": selected_blocks,
        "link_source_page_count": link_source_count,
        "followup_lead_count": len(leads),
        "followup_leads": leads,
        "pdf_leads": [item for item in leads if item["resource_type"] == "pdf"],
        "version_comparisons": version_comparisons,
        "evidence_policy": {
            "search_snippets_are_evidence": False,
            "anchor_text_is_evidence": False,
            "navigation_leads_require_acquisition": True,
            "selected_blocks_are_acquired_but_require_claim_gate_and_replay": True,
        },
        "passed": all(result["match_count"] > 0 for result in topic_results)
        and bool(selected_blocks),
    }


def run_navigation(
    spec_path: Path,
    *,
    output_path: Path | None = None,
) -> dict[str, Any]:
    load_env_file(Path(".env"))
    spec = ResearchNavigationSpec.model_validate_json(spec_path.read_text(encoding="utf-8"))
    with TaskStore() as store:
        context = store.get_task_context(spec.task_id)
        documents = store.load_json_artifacts(spec.task_id, "parsed_blocks")
        fetched = store.load_json_artifacts(spec.task_id, "fetch_metadata")
        report = build_navigation_report(
            spec,
            documents,
            fetched,
            lambda artifact_id: store.load_artifact_bytes(spec.task_id, artifact_id),
        )
        artifact_id, _, digest = store.save_json(
            task_id=spec.task_id,
            artifact_kind="research_navigation_report",
            filename="research-navigation-report.json",
            value=report,
            sensitivity=context["sensitivity"],
        )
        report["artifact_id"] = str(artifact_id)
        report["sha256"] = digest
        store.append_event(
            spec.task_id,
            "research_navigation.completed",
            "research-navigator",
            {
                "navigation_id": spec.id,
                "topics_covered": report["topic_coverage_count"],
                "selected_blocks": report["selected_block_count"],
                "followup_leads": report["followup_lead_count"],
                "pdf_leads": len(report["pdf_leads"]),
                "artifact_id": str(artifact_id),
            },
        )
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Navigate acquired research pages and plan follow-ups")
    parser.add_argument("--spec", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = run_navigation(args.spec, output_path=args.output)
    print(
        json.dumps(
            {
                "task_id": report["task_id"],
                "topics": report["topic_count"],
                "topics_covered": report["topic_coverage_count"],
                "selected_blocks": report["selected_block_count"],
                "followup_leads": report["followup_lead_count"],
                "pdf_leads": len(report["pdf_leads"]),
                "passed": report["passed"],
            },
            ensure_ascii=False,
        )
    )
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
