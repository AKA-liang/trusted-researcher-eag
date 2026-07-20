"""Classify and cluster the sources already preserved under a research task."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field
from trusted_researcher.acquisition.urls import normalize_url
from trusted_researcher.acquisition.document_links import extract_document_links
from trusted_researcher.environment import load_env_file
from trusted_researcher.task_store import TaskStore

from .classification import classify_source, domain_matches, registrable_domain
from .contracts import DomainPolicy, SourceAccessStatus, SourceDocument, SourceObservation
from .fingerprints import build_content_fingerprint
from .graph import SourceGraph, build_source_graph


class TaskSourceQualityConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = "0.1.0"
    subject_domains: set[str] = Field(default_factory=set)
    competitor_domains: set[str] = Field(default_factory=set)
    vendor_marketing_domains: set[str] = Field(default_factory=set)
    independent_media_domains: set[str] = Field(default_factory=set)
    seo_aggregator_domains: set[str] = Field(default_factory=set)

    def domain_policy(self, fallback_subject_domains: set[str]) -> DomainPolicy:
        return DomainPolicy(
            subject_domains=self.subject_domains or fallback_subject_domains,
            competitor_domains=self.competitor_domains,
            vendor_marketing_domains=self.vendor_marketing_domains,
            independent_media_domains=self.independent_media_domains,
            seo_aggregator_domains=self.seo_aggregator_domains,
        )


def _parse_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    candidate = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        try:
            parsed = datetime.strptime(candidate[:10], "%Y-%m-%d")
        except ValueError:
            return None
    return parsed.replace(tzinfo=parsed.tzinfo or UTC)


def _extract_document_links(body: bytes, content_type: str, base_url: str) -> dict[str, Any]:
    extracted = extract_document_links(body, content_type, base_url, limit=200)
    return {
        "canonical_url": extracted["canonical_url"],
        "outbound_urls": extracted["outbound_urls"],
        "outbound_links": extracted["links"],
        "link_text_is_evidence": False,
    }


def _load_fetched_content(
    store: TaskStore, task_id: UUID
) -> tuple[dict[str, dict[str, Any]], dict[str, str], dict[str, dict[str, Any]]]:
    fetch_by_url: dict[str, dict[str, Any]] = {}
    links_by_url: dict[str, dict[str, Any]] = {}
    for metadata in store.load_json_artifacts(task_id, "fetch_metadata"):
        try:
            normalized = normalize_url(metadata["final_url"])
            fetch_by_url[normalized] = metadata
            raw = store.load_artifact_bytes(task_id, UUID(metadata["raw_artifact_id"]))
            links_by_url[normalized] = _extract_document_links(
                raw, metadata.get("content_type", "application/octet-stream"), metadata["final_url"]
            )
        except (KeyError, TypeError, ValueError):
            continue

    text_by_url: dict[str, list[tuple[int, str]]] = {}
    for artifact_blocks in store.load_json_artifacts(task_id, "parsed_blocks"):
        for block in artifact_blocks:
            try:
                normalized = normalize_url(block["source_url"])
                text_by_url.setdefault(normalized, []).append((int(block["sequence"]), block["text"]))
            except (KeyError, TypeError, ValueError):
                continue
    joined = {
        url: "\n".join(text for _, text in sorted(blocks, key=lambda item: item[0]))
        for url, blocks in text_by_url.items()
    }
    return fetch_by_url, joined, links_by_url


def _candidate_rows(discovery_artifacts: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for discovery in discovery_artifacts:
        for query in discovery.get("queries", []):
            for provider in query.get("providers", []):
                for candidate in provider.get("candidates", []):
                    try:
                        normalized = normalize_url(candidate["url"])
                    except (KeyError, ValueError):
                        continue
                    row = rows.setdefault(
                        normalized,
                        {
                            "url": candidate["url"],
                            "title": candidate.get("title", ""),
                            "snippet": candidate.get("snippet", ""),
                            "published_at_hint": candidate.get("published_at_hint"),
                            "queries": set(),
                            "intents": set(),
                            "providers": set(),
                            "candidate_ids": set(),
                        },
                    )
                    row["queries"].add(query.get("id", ""))
                    row["intents"].add(query.get("intent", ""))
                    row["providers"].add(provider.get("provider", ""))
                    if candidate.get("id"):
                        row["candidate_ids"].add(candidate["id"])
                    if not row["title"] and candidate.get("title"):
                        row["title"] = candidate["title"]
                    if not row["snippet"] and candidate.get("snippet"):
                        row["snippet"] = candidate["snippet"]
    return rows


def _document_id(task_id: UUID, normalized_url: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"trusted-researcher:{task_id}:{normalized_url}")


def build_task_documents(
    *,
    task_id: UUID,
    discovery_artifacts: list[dict[str, Any]],
    fetch_by_url: dict[str, dict[str, Any]],
    text_by_url: dict[str, str],
    policy: DomainPolicy,
    as_of: date | None,
    links_by_url: dict[str, dict[str, Any]] | None = None,
) -> list[SourceDocument]:
    links_by_url = links_by_url or {}
    candidates = _candidate_rows(discovery_artifacts)
    for fetched_url in fetch_by_url:
        candidates.setdefault(
            fetched_url,
            {
                "url": fetched_url,
                "title": "",
                "snippet": "",
                "published_at_hint": None,
                "queries": set(),
                "intents": set(),
                "providers": set(),
                "candidate_ids": set(),
            },
        )

    documents: list[SourceDocument] = []
    for normalized_url, candidate in sorted(candidates.items()):
        fetched = fetch_by_url.get(normalized_url)
        body_text = text_by_url.get(normalized_url)
        observation = SourceObservation(
            url=candidate["url"],
            title=candidate["title"],
            snippet=candidate["snippet"],
            body_text=body_text,
            published_at=_parse_datetime(candidate.get("published_at_hint")),
            access_status=SourceAccessStatus.FETCHED if fetched else SourceAccessStatus.DISCOVERED_ONLY,
            discovery_only=fetched is None,
            metadata={
                "query_ids": sorted(candidate["queries"]),
                "query_intents": sorted(candidate["intents"]),
                "providers": sorted(candidate["providers"]),
                "candidate_ids": sorted(candidate["candidate_ids"]),
                "snippet_is_evidence": False,
                **links_by_url.get(normalized_url, {"canonical_url": None, "outbound_urls": []}),
            },
        )
        assessment = classify_source(observation, policy, as_of=as_of)
        fingerprint = build_content_fingerprint(body_text) if body_text and body_text.strip() else None
        document = SourceDocument(
            id=_document_id(task_id, normalized_url),
            task_id=task_id,
            artifact_id=UUID(fetched["raw_artifact_id"]) if fetched else None,
            original_url=candidate["url"],
            normalized_url=normalized_url,
            registrable_domain=registrable_domain(normalized_url),
            title=candidate["title"],
            published_at=observation.published_at,
            access_status=observation.access_status,
            content_sha256=fetched.get("sha256") if fetched else None,
            normalized_text_sha256=fingerprint.normalized_text_sha256 if fingerprint else None,
            simhash64=fingerprint.simhash64 if fingerprint else None,
            minhash_signature=fingerprint.minhash_signature if fingerprint else None,
            assessment=assessment,
            discovery_metadata=observation.metadata,
        )
        documents.append(document)
    return documents


def _persist_graph(store: TaskStore, task_id: UUID, graph: SourceGraph) -> dict[UUID, UUID]:
    independence_membership: dict[UUID, UUID] = {}
    for cluster in graph.clusters:
        cluster_id = store.upsert_source_cluster(
            task_id=task_id,
            cluster_kind=cluster.kind,
            cluster_key=cluster.key,
            representative_source_id=cluster.representative_source_id,
            metadata={"reasons": cluster.reasons, "member_count": len(cluster.member_source_ids)},
        )
        for source_id in cluster.member_source_ids:
            store.upsert_source_cluster_member(
                task_id=task_id,
                cluster_id=cluster_id,
                source_document_id=source_id,
                member_role="representative" if source_id == cluster.representative_source_id else "member",
                confidence=1.0,
                reasons=cluster.reasons,
            )
            if cluster.kind == "independence":
                independence_membership[source_id] = cluster_id
    for relation in graph.relations:
        store.add_source_relation(
            task_id=task_id,
            from_source_id=relation.from_source_id,
            to_source_id=relation.to_source_id,
            relation_type=relation.relation_type,
            confidence=relation.confidence,
            method=relation.method,
            reasons=relation.reasons,
            review_status=relation.review_status,
        )
    return independence_membership


def _calibration_packet(task_id: UUID, candidates: list[dict[str, Any]], limit: int = 15) -> dict[str, Any]:
    """Create a deterministic, category-stratified human review sample."""

    groups: dict[str, list[dict[str, Any]]] = {}
    for item in candidates:
        groups.setdefault(item["assessment"]["source_type"], []).append(item)
    for items in groups.values():
        items.sort(key=lambda item: hashlib.sha256(item["normalized_url"].encode("utf-8")).hexdigest())
    selected: list[dict[str, Any]] = []
    while len(selected) < min(limit, len(candidates)):
        added = False
        for source_type in sorted(groups):
            if groups[source_type] and len(selected) < limit:
                selected.append(groups[source_type].pop(0))
                added = True
        if not added:
            break
    return {
        "schema_version": "0.1.0",
        "task_id": str(task_id),
        "sampling_method": "deterministic_category_stratified",
        "instructions": (
            "Review the page identity and system reasons. Fill human_source_type and human_notes; "
            "do not treat the discovery snippet as evidence."
        ),
        "items": [
            {
                "sample_id": f"F2-CAL-{index:02d}",
                "source_id": item["id"],
                "title": item["title"],
                "url": item["normalized_url"],
                "system_source_type": item["assessment"]["source_type"],
                "system_independence": item["assessment"]["independence"],
                "system_relationship": item["assessment"]["publisher_relationship"],
                "system_directness": item["assessment"]["evidence_directness"],
                "system_confidence": item["assessment"]["classification_confidence"],
                "system_reasons": item["assessment"]["reasons"],
                "human_source_type": None,
                "human_notes": None,
            }
            for index, item in enumerate(selected, start=1)
        ],
    }


def run_task_source_quality(
    *,
    task_id: UUID,
    config_path: Path | None,
    output_path: Path | None,
    review_output_path: Path | None = None,
) -> dict[str, Any]:
    load_env_file(Path(".env"))
    config = (
        TaskSourceQualityConfig.model_validate_json(config_path.read_text(encoding="utf-8"))
        if config_path
        else TaskSourceQualityConfig()
    )
    with TaskStore() as store:
        context = store.get_task_context(task_id)
        fallback_domains = set(context["policy"].get("allowed_domains", []))
        policy = config.domain_policy(fallback_domains)
        as_of_value = context["policy"].get("as_of")
        as_of = date.fromisoformat(as_of_value) if as_of_value else None
        discovery = store.load_json_artifacts(task_id, "search_candidates")
        fetch_by_url, text_by_url, links_by_url = _load_fetched_content(store, task_id)
        documents = build_task_documents(
            task_id=task_id,
            discovery_artifacts=discovery,
            fetch_by_url=fetch_by_url,
            text_by_url=text_by_url,
            policy=policy,
            as_of=as_of,
            links_by_url=links_by_url,
        )
        for document in documents:
            persisted_id = store.upsert_source_document(document)
            if persisted_id != document.id:
                document.id = persisted_id
        graph = build_source_graph(documents)
        independence_membership = _persist_graph(store, task_id, graph)

        relation_by_source: dict[UUID, list[dict[str, Any]]] = {}
        for relation in graph.relations:
            relation_by_source.setdefault(relation.from_source_id, []).append(relation.model_dump(mode="json"))
        sources = []
        for document in documents:
            item = document.model_dump(mode="json")
            item["independence_cluster_id"] = str(independence_membership[document.id])
            item["upstream_relations"] = relation_by_source.get(document.id, [])
            item["upstream_status"] = (
                "identified" if item["upstream_relations"] else
                "not_evaluated_unfetched" if document.access_status == SourceAccessStatus.DISCOVERED_ONLY else
                "no_shared_upstream_detected"
            )
            sources.append(item)

        counterevidence = [
            item
            for item in sources
            if "counterevidence_discovery" in item["discovery_metadata"]["query_intents"]
            and not domain_matches(item["registrable_domain"], policy.subject_domains)
        ]
        calibration_packet = _calibration_packet(task_id, counterevidence)
        type_counts = Counter(item["assessment"]["source_type"] for item in counterevidence)
        independence_counts = Counter(item["assessment"]["independence"] for item in counterevidence)
        report = {
            "schema_version": "0.1.0",
            "task_id": str(task_id),
            "as_of": as_of.isoformat() if as_of else None,
            "classification_policy": config.model_dump(mode="json"),
            "source_page_count": graph.source_page_count,
            "fetched_source_page_count": sum(
                document.access_status == SourceAccessStatus.FETCHED for document in documents
            ),
            "independent_source_cluster_count": graph.independent_source_cluster_count,
            "counterevidence_candidate_page_count": len(counterevidence),
            "counterevidence_candidate_domain_count": len(
                {item["registrable_domain"] for item in counterevidence}
            ),
            "counterevidence_source_type_counts": dict(sorted(type_counts.items())),
            "counterevidence_independence_counts": dict(sorted(independence_counts.items())),
            "needs_review_count": sum(item["assessment"]["needs_review"] for item in counterevidence),
            "duplicate_relation_count": sum(
                relation.relation_type in {"exact_duplicate", "near_duplicate"} for relation in graph.relations
            ),
            "citation_relation_count": sum(
                relation.relation_type == "cites" for relation in graph.relations
            ),
            "upstream_relation_count": sum(
                relation.relation_type in {"upstream_source", "canonical_of"} for relation in graph.relations
            ),
            "limitations": [
                "Discovery-only candidates are classified as leads and are not admissible evidence.",
                "Unknown independence remains Unknown until publisher ownership and incentives are reviewed.",
                "Shared upstream detection requires fetched body text; unfetched candidates are reported as not evaluated.",
            ],
            "calibration_sample": calibration_packet["items"],
            "counterevidence_candidates": counterevidence,
            "all_sources": sources,
        }
        store.save_json(
            task_id=task_id,
            artifact_kind="source_quality_review_packet",
            filename="source-quality-review-packet.json",
            value=calibration_packet,
            sensitivity=context["sensitivity"],
        )
        artifact_id, _, digest = store.save_json(
            task_id=task_id,
            artifact_kind="source_quality_report",
            filename="source-quality-report.json",
            value=report,
            sensitivity=context["sensitivity"],
        )
        store.append_event(
            task_id,
            "source_quality.completed",
            "source-quality-runner",
            {
                "artifact_id": str(artifact_id),
                "sha256": digest,
                "source_pages": graph.source_page_count,
                "independent_clusters": graph.independent_source_cluster_count,
                "needs_review": report["needs_review_count"],
            },
        )
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if review_output_path:
        review_output_path.parent.mkdir(parents=True, exist_ok=True)
        review_output_path.write_text(
            json.dumps(calibration_packet, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return report


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Classify and cluster sources preserved under a task")
    parser.add_argument("--task-id", type=UUID, required=True)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--review-output", type=Path)
    return parser


def main() -> int:
    args = _parser().parse_args()
    report = run_task_source_quality(
        task_id=args.task_id,
        config_path=args.config,
        output_path=args.output,
        review_output_path=args.review_output,
    )
    print(
        json.dumps(
            {
                "task_id": report["task_id"],
                "source_pages": report["source_page_count"],
                "independent_clusters": report["independent_source_cluster_count"],
                "counterevidence_candidates": report["counterevidence_candidate_page_count"],
                "needs_review": report["needs_review_count"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
