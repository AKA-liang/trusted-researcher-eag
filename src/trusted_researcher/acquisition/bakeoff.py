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
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .contracts import SearchQuery, SourceIntent
from ..environment import load_env_file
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
    freshness: str | None = None
    include_domains: list[str] = Field(default_factory=list)
    exclude_domains: list[str] = Field(default_factory=list)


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


def retrieval_url_identity(url: str) -> str:
    """Provisional discovery identity; acquisition must still verify redirects/canonical."""

    normalized = normalize_url(url)
    parts = urlsplit(normalized)
    host = (parts.hostname or "").lower().removeprefix("www.")
    port = parts.port
    authority = f"{host}:{port}" if port and port not in {80, 443} else host
    path = parts.path.rstrip("/") or "/"
    return urlunsplit(("https", authority, path, parts.query, ""))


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
    returned_set = set(returned)
    returned_identities = {url: retrieval_url_identity(url) for url in returned}
    exact_matched_source_ids = sorted(
        source_id for source_id, aliases in gold_source_urls.items() if returned_set & aliases
    )
    equivalent_matched_source_ids = sorted(
        source_id
        for source_id, aliases in gold_source_urls.items()
        if source_id not in exact_matched_source_ids
        and set(returned_identities.values())
        & {retrieval_url_identity(alias) for alias in aliases}
    )
    matched_source_ids = sorted(
        set(exact_matched_source_ids) | set(equivalent_matched_source_ids)
    )
    all_gold_identities = {
        retrieval_url_identity(url)
        for aliases in gold_source_urls.values()
        for url in aliases
    }
    matched_urls = sorted(
        url for url, identity in returned_identities.items() if identity in all_gold_identities
    )
    return {
        "k": k,
        "gold_count": len(gold_source_urls),
        "hit_count": len(matched_source_ids),
        "recall": len(matched_source_ids) / len(gold_source_urls) if gold_source_urls else 0.0,
        "reciprocal_rank": next(
            (
                1 / (index + 1)
                for index, url in enumerate(returned)
                if returned_identities[url] in all_gold_identities
            ),
            0.0,
        ),
        "matched_source_ids": matched_source_ids,
        "exact_matched_source_ids": exact_matched_source_ids,
        "equivalent_matched_source_ids": equivalent_matched_source_ids,
        "matched_urls": matched_urls,
    }


async def run_provider(
    provider: SearchProvider,
    manifest: BakeoffManifest,
    *,
    k: int = 10,
) -> dict[str, Any]:
    query_results: list[dict[str, Any]] = []
    terminal_error: ProviderError | None = None

    def provider_error_fields(error: ProviderError | httpx.HTTPError) -> dict[str, Any]:
        if not isinstance(error, ProviderError):
            return {"error": str(error), "error_code": "transport_error"}
        return {
            "error": str(error),
            "error_code": error.code,
            "error_diagnostics": error.diagnostics,
        }

    for case in manifest.queries:
        if terminal_error is not None:
            query_results.append(
                {
                    "query_id": case.id,
                    "status": "skipped",
                    **provider_error_fields(terminal_error),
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
            continue
        query = SearchQuery(
            id=case.id,
            text=case.text,
            language=case.language,
            country=case.country,
            source_intent=case.source_intent,
            count=max(case.count, k),
            freshness=case.freshness,
            include_domains=case.include_domains,
            exclude_domains=case.exclude_domains,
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
                    "returned_candidates_at_k": [
                        {
                            "url": item.url,
                            "title": item.title,
                            "snippet": item.snippet,
                            "published_at_hint": item.published_at_hint,
                        }
                        for item in page.candidates[:k]
                    ],
                    **scores,
                }
            )
        except (ProviderError, httpx.HTTPError) as error:
            query_results.append(
                {
                    "query_id": case.id,
                    "status": "error",
                    **provider_error_fields(error),
                    "k": k,
                    "gold_count": len(_gold_source_urls(manifest, case)),
                    "hit_count": 0,
                    "recall": 0.0,
                    "reciprocal_rank": 0.0,
                    "returned_urls_at_k": [],
                    "returned_candidates_at_k": [],
                    "matched_source_ids": [],
                    "matched_urls": [],
                }
            )
            if isinstance(error, ProviderError) and (
                error.status_code in {401, 402, 403}
                or error.code in {"authentication_failed", "invalid_token", "usage_limit_exceeded"}
            ):
                terminal_error = error
    successful = [result for result in query_results if result["status"] == "ok"]
    errored = [result for result in query_results if result["status"] == "error"]
    skipped = [result for result in query_results if result["status"] == "skipped"]
    return {
        "provider": provider.name,
        "health": "unavailable" if terminal_error else ("degraded" if errored else "available"),
        "query_count": len(query_results),
        "successful_query_count": len(successful),
        "error_query_count": len(errored),
        "skipped_query_count": len(skipped),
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
    load_env_file(Path(".env"))
    return asyncio.run(_async_main(_parser().parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
