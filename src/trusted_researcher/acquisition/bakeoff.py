"""Gold-source search-provider bake-off runner."""

from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from statistics import fmean
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .contracts import SearchQuery, SourceIntent
from .providers import ProviderError, configured_providers, provider_configuration
from .providers.base import SearchProvider
from .urls import normalize_url


class GoldSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    title: str
    urls: list[str] = Field(min_length=1)
    source_family: str | None = None


class QueryCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    text: str
    gold_source_ids: list[str] = Field(min_length=1)
    language: str = "zh-CN"
    country: str | None = None
    source_intent: SourceIntent = SourceIntent.GENERAL
    count: int = Field(default=10, ge=1, le=50)


class BakeoffManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    title: str
    frozen_at: str
    sources: list[GoldSource] = Field(min_length=1)
    queries: list[QueryCase] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_references(self) -> "BakeoffManifest":
        source_ids = [source.id for source in self.sources]
        if len(source_ids) != len(set(source_ids)):
            raise ValueError("source IDs must be unique")
        query_ids = [query.id for query in self.queries]
        if len(query_ids) != len(set(query_ids)):
            raise ValueError("query IDs must be unique")
        missing = {
            source_id
            for query in self.queries
            for source_id in query.gold_source_ids
            if source_id not in set(source_ids)
        }
        if missing:
            raise ValueError(f"queries reference missing source IDs: {sorted(missing)}")
        return self


def load_manifest(path: Path) -> BakeoffManifest:
    return BakeoffManifest.model_validate_json(path.read_text(encoding="utf-8"))


def _gold_source_urls(manifest: BakeoffManifest, query: QueryCase) -> dict[str, set[str]]:
    by_id = {source.id: source for source in manifest.sources}
    return {
        source_id: {normalize_url(url) for url in by_id[source_id].urls}
        for source_id in query.gold_source_ids
    }


def score_urls(returned_urls: list[str], gold_urls: set[str], k: int) -> dict[str, Any]:
    return score_sources(returned_urls, {url: {url} for url in gold_urls}, k)


def score_sources(
    returned_urls: list[str],
    gold_source_urls: dict[str, set[str]],
    k: int,
) -> dict[str, Any]:
    returned = []
    for url in returned_urls[:k]:
        try:
            returned.append(normalize_url(url))
        except ValueError:
            continue
    matched_source_ids = sorted(
        source_id
        for source_id, aliases in gold_source_urls.items()
        if set(returned) & aliases
    )
    all_gold_urls = set().union(*gold_source_urls.values()) if gold_source_urls else set()
    return {
        "k": k,
        "gold_count": len(gold_source_urls),
        "hit_count": len(matched_source_ids),
        "recall": len(matched_source_ids) / len(gold_source_urls) if gold_source_urls else 0.0,
        "reciprocal_rank": next((1 / (index + 1) for index, url in enumerate(returned) if url in all_gold_urls), 0.0),
        "matched_source_ids": matched_source_ids,
        "matched_urls": sorted(set(returned) & all_gold_urls),
    }


async def run_provider(
    provider: SearchProvider,
    manifest: BakeoffManifest,
    *,
    k: int = 10,
) -> dict[str, Any]:
    query_results: list[dict[str, Any]] = []
    for case in manifest.queries:
        query = SearchQuery(
            id=case.id,
            text=case.text,
            language=case.language,
            country=case.country,
            source_intent=case.source_intent,
            count=max(case.count, k),
        )
        try:
            page = None
            for attempt in range(3):
                try:
                    page = await provider.search(query)
                    break
                except ProviderError as error:
                    recoverable = error.status_code == 429 or (
                        error.status_code is not None and error.status_code >= 500
                    )
                    if not recoverable or attempt == 2:
                        raise
                    delay = error.retry_after_seconds or (1.0 * (2**attempt))
                    await asyncio.sleep(min(max(delay, 0.25), 5.0))
                except httpx.TransportError:
                    if attempt == 2:
                        raise
                    await asyncio.sleep(1.0 * (2**attempt))
            assert page is not None
            scores = score_sources(
                [item.url for item in page.candidates],
                _gold_source_urls(manifest, case),
                k,
            )
            query_results.append(
                {
                    "query_id": case.id,
                    "status": "ok",
                    "elapsed_ms": page.elapsed_ms,
                    "returned_count": len(page.candidates),
                    "returned_urls_at_k": [item.url for item in page.candidates[:k]],
                    **scores,
                }
            )
        except (ProviderError, httpx.HTTPError) as error:
            query_results.append(
                {
                    "query_id": case.id,
                    "status": "error",
                    "error": str(error),
                    "k": k,
                    "gold_count": len(_gold_source_urls(manifest, case)),
                    "hit_count": 0,
                    "recall": 0.0,
                    "reciprocal_rank": 0.0,
                    "returned_urls_at_k": [],
                    "matched_source_ids": [],
                    "matched_urls": [],
                }
            )
    successful = [result for result in query_results if result["status"] == "ok"]
    return {
        "provider": provider.name,
        "query_count": len(query_results),
        "successful_query_count": len(successful),
        "mean_recall_at_k": fmean(result["recall"] for result in successful) if successful else 0.0,
        "mean_reciprocal_rank": fmean(result["reciprocal_rank"] for result in successful) if successful else 0.0,
        "mean_elapsed_ms": fmean(result["elapsed_ms"] for result in successful) if successful else None,
        "queries": query_results,
    }


async def run_bakeoff(manifest: BakeoffManifest, providers: dict[str, SearchProvider], *, k: int = 10) -> dict[str, Any]:
    results = await asyncio.gather(*(run_provider(provider, manifest, k=k) for provider in providers.values()))
    return {
        "schema_version": "0.1.0",
        "manifest_id": manifest.id,
        "manifest_frozen_at": manifest.frozen_at,
        "run_at": datetime.now(UTC).isoformat(),
        "k": k,
        "providers": results,
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Evaluate search providers against frozen gold URLs")
    parser.add_argument("--manifest", type=Path, help="JSON bake-off manifest")
    parser.add_argument("--providers", default="bocha,brave,exa,searxng")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--dry-run", action="store_true", help="Validate input and show configured providers")
    parser.add_argument("--list-providers", action="store_true")
    return parser


async def _async_main(args: argparse.Namespace) -> int:
    configuration = provider_configuration()
    if args.list_providers:
        print(json.dumps([asdict(item) for item in configuration], ensure_ascii=False, indent=2))
        return 0
    if not args.manifest:
        raise SystemExit("--manifest is required unless --list-providers is used")
    if args.k < 1 or args.k > 50:
        raise SystemExit("--k must be between 1 and 50")
    manifest = load_manifest(args.manifest)
    names = {name.strip().lower() for name in args.providers.split(",") if name.strip()}
    unknown = names - {item.name for item in configuration}
    if unknown:
        raise SystemExit(f"unknown providers: {', '.join(sorted(unknown))}")
    configured = [item.name for item in configuration if item.name in names and item.configured]
    if args.dry_run:
        print(
            json.dumps(
                {
                    "manifest_id": manifest.id,
                    "source_count": len(manifest.sources),
                    "query_count": len(manifest.queries),
                    "requested_providers": sorted(names),
                    "configured_providers": configured,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if not configured:
        raise SystemExit("no requested provider is configured; run --list-providers for environment variable names")
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        providers = configured_providers(client, names=set(configured))
        result = await run_bakeoff(manifest, providers, k=args.k)
    serialized = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(serialized + "\n", encoding="utf-8")
    else:
        print(serialized)
    return 0


def main() -> int:
    return asyncio.run(_async_main(_parser().parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
