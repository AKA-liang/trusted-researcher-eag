"""Rank discovery leads for bounded, claim-aware evidence acquisition."""

from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .contracts import CounterevidenceDimension, CounterevidencePlan
from ..acquisition.urls import normalize_url
from ..environment import load_env_file
from ..task_store import TaskStore


DIMENSION_TERMS = {
    CounterevidenceDimension.PRICE: {
        "price", "pricing", "cost", "billing", "seat", "team", "standard", "annual", "monthly", "usage", "credit",
    },
    CounterevidenceDimension.PRIVACY_MODE: {
        "privacy", "mode", "team", "admin", "workspace", "setting", "indexing", "telemetry",
    },
    CounterevidenceDimension.TRAINING: {
        "train", "training", "model", "provider", "data", "inference", "privacy", "policy",
    },
    CounterevidenceDimension.RETENTION: {
        "retention", "retain", "stored", "store", "zdr", "cache", "logs", "embedding", "metadata", "abuse", "prompt",
    },
    CounterevidenceDimension.AUDIT: {
        "soc", "audit", "attestation", "trust", "penetration", "security", "dpa", "control", "report",
    },
}

SOURCE_TYPE_SCORE = {
    "subject_content": 10,
    "official_product": 10,
    "official_policy": 10,
    "official_legal": 10,
    "official_security": 10,
    "government": 9,
    "academic": 8,
    "independent_analysis": 7,
    "press_release_syndication": 2,
    "vendor_marketing": 1,
    "competitor_content": 0,
    "seo_aggregator": -5,
    "community": -6,
}

INDEPENDENCE_SCORE = {
    "first_party": 0,
    "independent": 5,
    "unknown": 0,
    "interested_third_party": -3,
    "community": -5,
}

UPSTREAM_DOMAINS = {
    "anysphere.inc",
    "anthropic.com",
    "cursor.com",
    "docs.github.com",
    "google.com",
    "openai.com",
    "trust.cursor.com",
    "x.ai",
}


def _tokens(value: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", value.lower()))


def _domain_matches(domain: str, expected: set[str]) -> bool:
    return any(domain == item or domain.endswith(f".{item}") for item in expected)


def _discovery_metadata(discovery: dict[str, Any]) -> dict[str, dict[str, Any]]:
    metadata: dict[str, dict[str, Any]] = {}
    for query in discovery["queries"]:
        for provider in query["providers"]:
            for candidate in provider.get("candidates", []):
                try:
                    url = normalize_url(candidate["url"])
                except ValueError:
                    continue
                row = metadata.setdefault(
                    url,
                    {
                        "title": candidate.get("title", ""),
                        "snippets": [],
                        "query_ids": set(),
                        "dimensions": set(),
                        "strategies": set(),
                        "providers": set(),
                        "best_rank": 999,
                    },
                )
                if len(candidate.get("title", "")) > len(row["title"]):
                    row["title"] = candidate.get("title", "")
                if candidate.get("snippet"):
                    row["snippets"].append(candidate["snippet"])
                row["query_ids"].add(query["id"])
                row["dimensions"].add(query["dimension"])
                row["strategies"].add(query["strategy"])
                row["providers"].add(provider["provider"])
                row["best_rank"] = min(row["best_rank"], int(candidate.get("provider_rank", 999)))
    return metadata


def score_candidate(
    item: dict[str, Any],
    metadata: dict[str, Any],
    dimension: CounterevidenceDimension,
) -> tuple[float, list[str]]:
    assessment = item["assessment"]
    domain = item["registrable_domain"]
    combined = " ".join(
        [item.get("normalized_url", ""), metadata.get("title", ""), *metadata.get("snippets", [])]
    )
    tokens = _tokens(combined)
    reasons = []
    score = float(SOURCE_TYPE_SCORE.get(assessment["source_type"], -1))
    reasons.append(f"source_type:{assessment['source_type']}")
    score += INDEPENDENCE_SCORE.get(assessment["independence"], -1)
    reasons.append(f"independence:{assessment['independence']}")
    entity_match = "cursor" in tokens or "anysphere" in tokens
    upstream = _domain_matches(domain, UPSTREAM_DOMAINS)
    if entity_match:
        score += 9
        reasons.append("subject_entity_match")
    elif upstream:
        score += 4
        reasons.append("recognized_upstream_domain")
    else:
        score -= 20
        reasons.append("missing_subject_entity")
    term_overlap = len(tokens & DIMENSION_TERMS[dimension])
    score += min(term_overlap, 7) * 1.5
    reasons.append(f"dimension_term_overlap:{term_overlap}")
    provider_count = len(metadata.get("providers", []))
    if provider_count > 1:
        score += (provider_count - 1) * 2
        reasons.append(f"provider_consensus:{provider_count}")
    if "exa" in metadata.get("providers", set()):
        score += 2
        reasons.append("exa_result")
    best_rank = metadata.get("best_rank", 999)
    if best_rank <= 10:
        score += (11 - best_rank) * 0.25
        reasons.append(f"provider_rank:{best_rank}")
    timeliness = assessment.get("timeliness")
    if timeliness == "current":
        score += 2
    elif timeliness == "recent":
        score += 1
    elif timeliness == "dated":
        score -= 2
    elif timeliness == "stale":
        score -= 4
    if item["normalized_url"].startswith("https://"):
        score += 1
    return round(score, 3), reasons


def build_fetch_manifest(
    plan: CounterevidencePlan,
    source_quality: dict[str, Any],
    discovery: dict[str, Any],
    *,
    per_dimension: int = 8,
    max_pages: int = 40,
) -> dict[str, Any]:
    metadata_by_url = _discovery_metadata(discovery)
    candidates_by_dimension: dict[CounterevidenceDimension, list[dict[str, Any]]] = defaultdict(list)
    # The source-quality report deliberately excludes subject-owned pages from
    # ``counterevidence_candidates`` because they are not independent.  F3 still
    # needs those pages as primary evidence and as the upstream statement that a
    # third-party claim may contradict.  Rank the complete discovery pool here,
    # but only when the page was found by a counterevidence query.
    source_pool = [
        item
        for item in source_quality["all_sources"]
        if "counterevidence_discovery"
        in item.get("discovery_metadata", {}).get("query_intents", [])
    ]
    for item in source_pool:
        if item["access_status"] != "discovered_only":
            continue
        url = item["normalized_url"]
        metadata = metadata_by_url.get(url)
        if not metadata:
            continue
        for raw_dimension in metadata["dimensions"]:
            dimension = CounterevidenceDimension(raw_dimension)
            score, reasons = score_candidate(item, metadata, dimension)
            if "missing_subject_entity" in reasons and "recognized_upstream_domain" not in reasons:
                continue
            candidates_by_dimension[dimension].append(
                {
                    "url": url,
                    "title": metadata["title"] or item.get("title", ""),
                    "registrable_domain": item["registrable_domain"],
                    "dimension": dimension.value,
                    "score": score,
                    "reasons": reasons,
                    "query_ids": sorted(metadata["query_ids"]),
                    "strategies": sorted(metadata["strategies"]),
                    "providers": sorted(metadata["providers"]),
                    "best_provider_rank": metadata["best_rank"],
                    "source_type": item["assessment"]["source_type"],
                    "independence": item["assessment"]["independence"],
                    "independence_cluster_id": item.get("independence_cluster_id"),
                    "needs_review": item["assessment"]["needs_review"],
                }
            )
    selected_by_url: dict[str, dict[str, Any]] = {}
    dimension_selection_counts = {}
    for dimension in CounterevidenceDimension:
        ranked = sorted(candidates_by_dimension[dimension], key=lambda row: (-row["score"], row["url"]))
        selected_clusters = set()
        selected_for_dimension = 0
        for row in ranked:
            # A publisher-level first-party cluster is an independence signal,
            # not a duplicate-content signal.  Distinct official policy pages
            # must remain eligible because they define different product scopes.
            cluster = (
                row["url"]
                if row["independence"] == "first_party"
                else row.get("independence_cluster_id") or row["url"]
            )
            if cluster in selected_clusters:
                continue
            if row["source_type"] in {"community", "seo_aggregator"}:
                continue
            selected_clusters.add(cluster)
            selected_for_dimension += 1
            existing = selected_by_url.get(row["url"])
            if existing:
                existing["dimensions"] = sorted(set(existing["dimensions"]) | {dimension.value})
                existing["query_ids"] = sorted(set(existing["query_ids"]) | set(row["query_ids"]))
                existing["strategies"] = sorted(set(existing["strategies"]) | set(row["strategies"]))
                existing["score"] = max(existing["score"], row["score"])
            else:
                selected_by_url[row["url"]] = {**row, "dimensions": [dimension.value]}
            if selected_for_dimension >= per_dimension:
                break
        dimension_selection_counts[dimension.value] = selected_for_dimension
    selected = sorted(selected_by_url.values(), key=lambda row: (-row["score"], row["url"]))[:max_pages]
    selected_urls = {row["url"] for row in selected}
    selected_by_dimension = {
        dimension.value: sum(dimension.value in row["dimensions"] for row in selected)
        for dimension in CounterevidenceDimension
    }
    claim_ids_by_dimension = {
        dimension.value: [
            target.claim_external_id for target in plan.targets if target.dimension == dimension
        ]
        for dimension in CounterevidenceDimension
    }
    for row in selected:
        row["claim_ids"] = sorted(
            {
                claim_id
                for dimension in row["dimensions"]
                for claim_id in claim_ids_by_dimension[dimension]
            }
        )
    return {
        "schema_version": "0.1.0",
        "task_id": str(plan.task_id),
        "plan_id": plan.id,
        "candidate_count": len(source_quality["counterevidence_candidates"]),
        "source_pool_count": len(source_pool),
        "ranked_candidate_count": sum(len(rows) for rows in candidates_by_dimension.values()),
        "selected_page_count": len(selected),
        "selected_unique_url_count": len(selected_urls),
        "selected_by_dimension": selected_by_dimension,
        "requested_per_dimension": per_dimension,
        "max_pages": max_pages,
        "selection_policy": {
            "includes_subject_owned_primary_sources": True,
            "requires_subject_entity_or_recognized_upstream": True,
            "excludes_community_and_seo_from_initial_fetch": True,
            "deduplicates_within_dimension_by_independence_cluster": True,
            "keeps_distinct_first_party_documents": True,
            "snippets_are_ranking_features_not_evidence": True,
        },
        "selected": selected,
    }


def prioritize_candidates(
    plan_path: Path,
    source_quality_path: Path,
    *,
    output_path: Path | None = None,
    per_dimension: int = 8,
    max_pages: int = 40,
    persist: bool = True,
) -> dict[str, Any]:
    load_env_file(Path(".env"))
    plan = CounterevidencePlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
    source_quality = json.loads(source_quality_path.read_text(encoding="utf-8"))
    with TaskStore() as store:
        discoveries = store.load_json_artifacts(plan.task_id, "counterevidence_search_results")
        if not discoveries:
            raise ValueError("task has no counterevidence search results")
        manifest = build_fetch_manifest(
            plan,
            source_quality,
            discoveries[-1],
            per_dimension=per_dimension,
            max_pages=max_pages,
        )
        if persist:
            artifact_id, _, _ = store.save_json(
                task_id=plan.task_id,
                artifact_kind="counterevidence_fetch_manifest",
                filename="counterevidence-fetch-manifest.json",
                value=manifest,
                sensitivity="public",
            )
            manifest["artifact_id"] = str(artifact_id)
            store.append_event(
                plan.task_id,
                "counterevidence.fetch_planned",
                "counterevidence-prioritizer",
                {
                    "selected_page_count": manifest["selected_page_count"],
                    "selected_by_dimension": manifest["selected_by_dimension"],
                    "artifact_id": str(artifact_id),
                },
            )
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="Prioritize counterevidence candidates for acquisition")
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--source-quality", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--per-dimension", type=int, default=8)
    parser.add_argument("--max-pages", type=int, default=40)
    args = parser.parse_args()
    result = prioritize_candidates(
        args.plan,
        args.source_quality,
        output_path=args.output,
        per_dimension=args.per_dimension,
        max_pages=args.max_pages,
    )
    print(
        json.dumps(
            {
                "task_id": result["task_id"],
                "selected_page_count": result["selected_page_count"],
                "selected_by_dimension": result["selected_by_dimension"],
            },
            ensure_ascii=False,
        )
    )
    return 0 if all(result["selected_by_dimension"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
