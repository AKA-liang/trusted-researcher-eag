"""Execute a frozen counterevidence plan across configured search providers."""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .contracts import (
    AttemptStatus,
    CounterevidenceAttempt,
    CounterevidencePlan,
    CounterevidenceStatus,
)
from .planner import query_spec_hash
from ..acquisition.contracts import SearchQuery, SourceIntent
from ..acquisition.providers.base import ProviderError, SearchProvider
from ..acquisition.providers.factory import configured_providers
from ..environment import load_env_file
from ..task_store import TaskStore


async def _execute_provider(
    provider_name: str,
    provider: SearchProvider | None,
    query: Any,
    semaphore: asyncio.Semaphore,
) -> tuple[dict[str, Any], CounterevidenceAttempt]:
    started_at = datetime.now(UTC)
    if provider is None:
        finished_at = datetime.now(UTC)
        attempt = CounterevidenceAttempt(
            query_id=query.id,
            provider=provider_name,
            started_at=started_at,
            finished_at=finished_at,
            status=AttemptStatus.FAILED,
            error_code="provider_not_configured",
        )
        return {"provider": provider_name, "status": "error", "error": attempt.error_code, "candidates": []}, attempt
    search_query = SearchQuery(
        id=query.id,
        text=query.text,
        language=query.language,
        source_intent=SourceIntent.COUNTEREVIDENCE,
        count=10,
        freshness=query.freshness,
        include_domains=query.include_domains,
        exclude_domains=query.exclude_domains,
    )
    try:
        async with semaphore:
            response = await provider.search(search_query)
        candidates = [candidate.model_dump(mode="json") for candidate in response.candidates]
        domains = {
            (urlsplit(candidate["url"]).hostname or "").lower().rstrip(".")
            for candidate in candidates
            if urlsplit(candidate["url"]).hostname
        }
        status = AttemptStatus.SUCCESS if candidates else AttemptStatus.EMPTY
        attempt = CounterevidenceAttempt(
            query_id=query.id,
            provider=provider_name,
            started_at=started_at,
            finished_at=datetime.now(UTC),
            status=status,
            request_id=response.request_id,
            elapsed_ms=response.elapsed_ms,
            candidate_count=len(candidates),
            unique_domain_count=len(domains),
        )
        return {
            "provider": provider_name,
            "status": "ok",
            "request_id": response.request_id,
            "elapsed_ms": response.elapsed_ms,
            "candidates": candidates,
        }, attempt
    except Exception as error:
        if isinstance(error, (ProviderError, httpx.HTTPError)):
            error_code = type(error).__name__
        else:
            error_code = f"unexpected_{type(error).__name__}"
        attempt = CounterevidenceAttempt(
            query_id=query.id,
            provider=provider_name,
            started_at=started_at,
            finished_at=datetime.now(UTC),
            status=AttemptStatus.FAILED,
            error_code=error_code,
        )
        return {"provider": provider_name, "status": "error", "error": error_code, "candidates": []}, attempt


async def execute_search_plan(
    plan: CounterevidencePlan,
    providers: dict[str, SearchProvider],
    *,
    concurrency: int = 8,
) -> tuple[dict[str, Any], list[CounterevidenceAttempt]]:
    semaphore = asyncio.Semaphore(concurrency)
    requested_providers = sorted({name for query in plan.queries for name in query.providers})
    tasks: list[asyncio.Task[tuple[dict[str, Any], CounterevidenceAttempt]]] = []
    task_keys: list[tuple[str, str]] = []
    for query in plan.queries:
        for provider_name in query.providers:
            tasks.append(
                asyncio.create_task(
                    _execute_provider(provider_name, providers.get(provider_name), query, semaphore)
                )
            )
            task_keys.append((query.id, provider_name))
    responses = await asyncio.gather(*tasks)
    by_query: dict[str, list[dict[str, Any]]] = {query.id: [] for query in plan.queries}
    attempts: list[CounterevidenceAttempt] = []
    for (query_id, _), (provider_result, attempt) in zip(task_keys, responses, strict=True):
        by_query[query_id].append(provider_result)
        attempts.append(attempt)
    discovery = {
        "schema_version": "0.1.0",
        "task_id": str(plan.task_id),
        "plan_id": plan.id,
        "providers": requested_providers,
        "queries": [
            {
                "id": query.id,
                "text": query.text,
                "intent": "counterevidence_discovery",
                "dimension": query.dimension.value,
                "strategy": query.strategy.value,
                "claim_ids": query.claim_ids,
                "providers": by_query[query.id],
            }
            for query in plan.queries
        ],
    }
    return discovery, attempts


async def run_search_plan(
    plan_path: Path,
    *,
    output_path: Path | None = None,
    concurrency: int = 8,
) -> dict[str, Any]:
    load_env_file(Path(".env"))
    plan = CounterevidencePlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
    timeout = httpx.Timeout(25, connect=10)
    async with httpx.AsyncClient(timeout=timeout) as client:
        requested_names = {name for query in plan.queries for name in query.providers}
        providers = configured_providers(client, names=requested_names)
        discovery, attempts = await execute_search_plan(plan, providers, concurrency=concurrency)
    with TaskStore() as store:
        for target in plan.targets:
            store.upsert_claim_research_state(
                task_id=plan.task_id,
                target=target.model_copy(update={"counterevidence_status": CounterevidenceStatus.SEARCHING}),
            )
        result_artifact_id, _, digest = store.save_json(
            task_id=plan.task_id,
            artifact_kind="counterevidence_search_results",
            filename="counterevidence-search-results.json",
            value=discovery,
            sensitivity="public",
        )
        store.save_json(
            task_id=plan.task_id,
            artifact_kind="search_candidates",
            filename="counterevidence-search-candidates.json",
            value=discovery,
            sensitivity="public",
            parent_artifact_id=result_artifact_id,
        )
        query_database_ids = {}
        for query in plan.queries:
            query_database_ids[query.id] = store.upsert_counterevidence_query(
                task_id=plan.task_id,
                query=query,
                spec_hash=query_spec_hash(query),
            )
        for attempt in attempts:
            store.record_counterevidence_attempt(
                task_id=plan.task_id,
                query_id=query_database_ids[attempt.query_id],
                attempt=attempt,
                result_artifact_id=result_artifact_id,
            )
        successful = sum(attempt.status in {AttemptStatus.SUCCESS, AttemptStatus.EMPTY} for attempt in attempts)
        failed = len(attempts) - successful
        candidates = sum(attempt.candidate_count for attempt in attempts)
        store.append_event(
            plan.task_id,
            "counterevidence.search_completed",
            "counterevidence-search-runner",
            {
                "plan_id": plan.id,
                "attempt_count": len(attempts),
                "successful_or_empty": successful,
                "failed": failed,
                "candidate_count_before_dedup": candidates,
                "result_artifact_id": str(result_artifact_id),
            },
        )
    summary = {
        "schema_version": "0.1.0",
        "task_id": str(plan.task_id),
        "plan_id": plan.id,
        "result_artifact_id": str(result_artifact_id),
        "sha256": digest,
        "query_count": len(plan.queries),
        "attempt_count": len(attempts),
        "successful_or_empty": successful,
        "failed": failed,
        "candidate_count_before_dedup": candidates,
        "configured_providers": sorted(providers),
        "passed": successful >= len(plan.queries) * 2,
    }
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Execute a frozen counterevidence search plan")
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--concurrency", type=int, default=8)
    args = parser.parse_args()
    result = asyncio.run(run_search_plan(args.plan, output_path=args.output, concurrency=args.concurrency))
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
