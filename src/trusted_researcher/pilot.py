"""Runnable vertical-slice pilot: discover, fetch, snapshot, parse, and assess coverage."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field

from .acquisition.browser_fetcher import SafeBrowserFetcher
from .acquisition.contracts import SearchQuery, SourceIntent
from .acquisition.html_blocks import parse_html_blocks
from .acquisition.http_fetcher import FetchFailure, SafeHTTPFetcher, domain_is_allowed
from .acquisition.network import create_pinned_async_client
from .acquisition.providers import configured_providers
from .acquisition.providers.base import ProviderError
from .acquisition.router import ContentFetcherRouter
from .acquisition.security import ResilientHostResolver
from .acquisition.text_blocks import parse_text_blocks
from .acquisition.urls import normalize_url
from .environment import load_env_file
from .task_store import TaskStore


class PilotQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    text: str
    intent: str


class PilotAcceptance(BaseModel):
    model_config = ConfigDict(extra="forbid")
    minimum_successful_pages: int
    minimum_official_source_families: int
    minimum_replayable_blocks: int
    minimum_dimensions_with_evidence: int
    maximum_unsupported_material_claims: int


class PilotSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    title: str
    as_of: str
    question: str
    language: str
    sensitivity: str
    allowed_domains: list[str]
    queries: list[PilotQuery]
    seed_urls: list[str]
    max_discovered_urls: int = Field(ge=1, le=100)
    max_fetched_pages: int = Field(ge=1, le=50)
    required_dimensions: list[str]
    acceptance: PilotAcceptance


DIMENSION_TERMS = {
    "current_price": ("$", "per user", "per month", "/ mo", "pricing"),
    "plan_features": ("teams", "saml", "oidc", "sso", "admin", "analytics", "enterprise"),
    "privacy_mode_training_commitment": ("privacy mode", "not used for training", "model providers", "code data"),
    "data_retention_or_processing": ("retention", "retain", "stored", "storage", "process", "telemetry"),
    "contractual_or_policy_boundary": ("terms", "privacy policy", "data processing", "subprocessor", "dpa"),
    "change_history": ("changelog", "effective", "last updated", "june 2026", "pricing update"),
    "unknowns": ("contact sales", "may", "except", "subject to", "does not include"),
    "independent_verification": ("independent audit", "soc 2", "penetration test", "third-party assessment"),
}


def load_spec(path: Path) -> PilotSpec:
    return PilotSpec.model_validate_json(path.read_text(encoding="utf-8"))


def source_document_family(url: str) -> str:
    path = urlsplit(url).path.lower()
    for family in ("pricing", "security", "data-use", "privacy", "terms", "changelog", "help"):
        if family in path:
            return family
    return "other_official"


def evaluate_dimension_coverage(blocks: list[dict[str, Any]], dimensions: list[str]) -> dict[str, Any]:
    coverage: dict[str, Any] = {}
    for dimension in dimensions:
        terms = DIMENSION_TERMS.get(dimension, ())
        matching = [
            {"source_url": block["source_url"], "block_id": block["id"], "matched_terms": sorted({term for term in terms if term in block["text"].lower()})}
            for block in blocks
            if any(term in block["text"].lower() for term in terms)
        ]
        coverage[dimension] = {
            "present": bool(matching),
            "matching_block_count": len(matching),
            "examples": matching[:5],
        }
    return coverage


async def discover(spec: PilotSpec, client: httpx.AsyncClient) -> dict[str, Any]:
    providers = configured_providers(client, names={"exa", "searxng"})
    output: dict[str, Any] = {"providers": sorted(providers), "queries": []}
    for case in spec.queries:
        query = SearchQuery(
            id=case.id,
            text=case.text,
            language=spec.language,
            source_intent=SourceIntent.COUNTEREVIDENCE if case.intent == "counterevidence_discovery" else SourceIntent.OFFICIAL,
            count=10,
        )
        query_result: dict[str, Any] = {"id": case.id, "text": case.text, "intent": case.intent, "providers": []}
        calls = [(name, provider.search(query)) for name, provider in providers.items()]
        responses = await asyncio.gather(*(call for _, call in calls), return_exceptions=True)
        for (name, _), response in zip(calls, responses, strict=True):
            if isinstance(response, Exception):
                error = str(response) if isinstance(response, (ProviderError, httpx.HTTPError)) else type(response).__name__
                query_result["providers"].append({"provider": name, "status": "error", "error": error, "candidates": []})
                continue
            query_result["providers"].append(
                {
                    "provider": name,
                    "status": "ok",
                    "elapsed_ms": response.elapsed_ms,
                    "candidates": [candidate.model_dump(mode="json") for candidate in response.candidates],
                }
            )
        output["queries"].append(query_result)
    return output


def select_fetch_urls(spec: PilotSpec, discovery: dict[str, Any]) -> list[str]:
    selected: list[str] = []
    seen: set[str] = set()

    def add(url: str) -> None:
        try:
            normalized = normalize_url(url)
        except ValueError:
            return
        host = urlsplit(normalized).hostname or ""
        if not domain_is_allowed(host, set(spec.allowed_domains)) or normalized in seen:
            return
        seen.add(normalized)
        selected.append(normalized)

    for url in spec.seed_urls:
        add(url)
    for query in discovery["queries"]:
        for provider in query["providers"]:
            for candidate in provider["candidates"]:
                add(candidate["url"])
                if len(selected) >= spec.max_fetched_pages:
                    return selected
    return selected[: spec.max_fetched_pages]


async def run_pilot(
    spec_path: Path,
    output_path: Path | None,
    *,
    browser_channel: str | None = None,
) -> dict[str, Any]:
    load_env_file(Path(".env"))
    spec = load_spec(spec_path)
    timeout = httpx.Timeout(20, connect=10)
    resolver = ResilientHostResolver()
    connection_trace: list[dict[str, Any]] = []
    with TaskStore() as store:
        async with httpx.AsyncClient(timeout=timeout) as discovery_client:
            async with create_pinned_async_client(
                timeout=timeout,
                resolver=resolver,
                connection_trace=connection_trace,
            ) as acquisition_client:
                return await _run_pilot_with_resources(
                    spec,
                    discovery_client,
                    acquisition_client,
                    store,
                    output_path,
                    browser_channel=browser_channel,
                    resolver=resolver,
                    connection_trace=connection_trace,
                )


async def _run_pilot_with_resources(
    spec: PilotSpec,
    discovery_client: httpx.AsyncClient,
    acquisition_client: httpx.AsyncClient,
    store: TaskStore,
    output_path: Path | None,
    *,
    browser_channel: str | None = None,
    resolver: ResilientHostResolver,
    connection_trace: list[dict[str, Any]],
) -> dict[str, Any]:
        task_id = store.create_task(
            title=spec.title,
            task_type="vertical_slice_validation",
            sensitivity=spec.sensitivity,
            created_by="local-dev",
            policy={"spec_id": spec.id, "as_of": spec.as_of, "allowed_domains": spec.allowed_domains},
        )
        store.set_task_status(task_id, "running")
        store.save_json(
            task_id=task_id,
            artifact_kind="research_spec",
            filename="research-spec.json",
            value=spec.model_dump(mode="json"),
            sensitivity=spec.sensitivity,
        )
        try:
            discovery = await discover(spec, discovery_client)
            store.save_json(
                task_id=task_id,
                artifact_kind="search_candidates",
                filename="search-candidates.json",
                value=discovery,
                sensitivity=spec.sensitivity,
            )
            independent_domains = sorted(
                {
                    urlsplit(candidate["url"]).hostname
                    for query in discovery["queries"]
                    if query["intent"] == "counterevidence_discovery"
                    for provider in query["providers"]
                    for candidate in provider["candidates"]
                    if urlsplit(candidate["url"]).hostname
                    and not domain_is_allowed(urlsplit(candidate["url"]).hostname or "", set(spec.allowed_domains))
                }
            )
            selected_urls = select_fetch_urls(spec, discovery)
            static_fetcher = SafeHTTPFetcher(
                acquisition_client,
                allowed_domains=set(spec.allowed_domains),
                resolver=resolver,
            )
            browser_fetcher = SafeBrowserFetcher(
                allowed_domains=set(spec.allowed_domains),
                robots_fetcher=static_fetcher,
                browser_channel=browser_channel,
                resolver=resolver,
            )
            fetcher = ContentFetcherRouter(static_fetcher, browser_fetcher)
            pages: list[dict[str, Any]] = []
            all_blocks: list[dict[str, Any]] = []
            failures: list[dict[str, str]] = []
            for index, url in enumerate(selected_urls, start=1):
                try:
                    acquisition = await fetcher.fetch(url)
                    selected = acquisition.selected
                    page = selected.page
                    robots_id, _, _ = store.save_artifact(
                        task_id=task_id,
                        artifact_kind="robots_txt",
                        filename=f"robots-{urlsplit(page.robots.robots_url).hostname}.txt",
                        data=page.robots.body,
                        content_type="text/plain",
                        sensitivity=spec.sensitivity,
                        source_url=page.robots.robots_url,
                    )
                    attempt_records: list[dict[str, Any]] = []
                    parent_attempt_id = None
                    raw_id = None
                    object_key = None
                    for attempt_index, attempt in enumerate(acquisition.attempts, start=1):
                        if "html" in attempt.page.content_type:
                            extension = "html"
                        elif attempt.page.content_type.startswith("text/"):
                            extension = "md" if attempt.page.content_type in {"text/plain", "text/markdown"} else "txt"
                        else:
                            extension = "bin"
                        artifact_kind = (
                            "rendered_browser_dom" if attempt.render_mode.value == "browser" else "raw_http_response"
                        )
                        attempt_id, attempt_object_key, _ = store.save_artifact(
                            task_id=task_id,
                            artifact_kind=artifact_kind,
                            filename=f"page-{index:02d}-attempt-{attempt_index:02d}.{extension}",
                            data=attempt.page.body,
                            content_type=attempt.page.content_type,
                            sensitivity=spec.sensitivity,
                            source_url=attempt.page.final_url,
                            parent_artifact_id=parent_attempt_id,
                        )
                        if getattr(attempt.page, "screenshot", None):
                            store.save_artifact(
                                task_id=task_id,
                                artifact_kind="browser_screenshot",
                                filename=f"page-{index:02d}-attempt-{attempt_index:02d}.png",
                                data=attempt.page.screenshot,
                                content_type="image/png",
                                sensitivity=spec.sensitivity,
                                source_url=attempt.page.final_url,
                                parent_artifact_id=attempt_id,
                            )
                        attempt_records.append(
                            {
                                "artifact_id": str(attempt_id),
                                "object_key": attempt_object_key,
                                "render_mode": attempt.render_mode.value,
                                "fetcher": attempt.fetcher,
                                "fetcher_version": attempt.fetcher_version,
                                "status_code": attempt.page.status_code,
                                "sha256": attempt.page.sha256,
                                "block_count_at_route": attempt.assessment.block_count,
                                "evidence_usable": attempt.assessment.evidence_usable,
                                "assessment_reason": attempt.assessment.reason,
                                "metadata": getattr(attempt.page, "metadata", {}),
                            }
                        )
                        parent_attempt_id = attempt_id
                        if attempt is selected:
                            raw_id = attempt_id
                            object_key = attempt_object_key
                    assert raw_id is not None and object_key is not None
                    blocks = []
                    if "html" in page.content_type or page.content_type.startswith("text/"):
                        parsed = (
                            parse_html_blocks(page.body, source_id=page.final_url, artifact_id=raw_id)
                            if "html" in page.content_type
                            else parse_text_blocks(
                                page.body,
                                source_id=page.final_url,
                                artifact_id=raw_id,
                                content_type=page.content_type,
                            )
                        )
                        blocks = [
                            {**block.model_dump(mode="json"), "source_url": page.final_url}
                            for block in parsed
                        ]
                        store.save_json(
                            task_id=task_id,
                            artifact_kind="parsed_blocks",
                            filename=f"page-{index:02d}-blocks.json",
                            value=blocks,
                            sensitivity=spec.sensitivity,
                            source_url=page.final_url,
                            parent_artifact_id=raw_id,
                        )
                        all_blocks.extend(blocks)
                    metadata = {
                        "requested_url": page.requested_url,
                        "final_url": page.final_url,
                        "redirect_chain": page.redirect_chain,
                        "status_code": page.status_code,
                        "content_type": page.content_type,
                        "sha256": page.sha256,
                        "raw_artifact_id": str(raw_id),
                        "raw_object_key": object_key,
                        "robots_artifact_id": str(robots_id),
                        "robots_decision": page.robots.decision,
                        "render_mode": selected.render_mode.value,
                        "fetcher": selected.fetcher,
                        "fetcher_version": selected.fetcher_version,
                        "fallback_reason": acquisition.fallback_reason,
                        "attempts": attempt_records,
                        "block_count": len(blocks),
                        "document_family": source_document_family(page.final_url),
                    }
                    store.save_json(
                        task_id=task_id,
                        artifact_kind="fetch_metadata",
                        filename=f"page-{index:02d}-fetch.json",
                        value=metadata,
                        sensitivity=spec.sensitivity,
                        source_url=page.final_url,
                        parent_artifact_id=raw_id,
                    )
                    pages.append(metadata)
                    store.append_event(
                        task_id,
                        "page.fetched",
                        "pilot-runner",
                        {
                            "url": page.final_url,
                            "blocks": len(blocks),
                            "render_mode": selected.render_mode.value,
                            "fallback_reason": acquisition.fallback_reason,
                        },
                    )
                except (FetchFailure, httpx.HTTPError) as error:
                    failure = {"url": url, "code": getattr(error, "code", type(error).__name__), "error": str(error)}
                    failures.append(failure)
                    store.append_event(task_id, "page.fetch_failed", "pilot-runner", failure)

            coverage = evaluate_dimension_coverage(all_blocks, spec.required_dimensions)
            families = sorted({page["document_family"] for page in pages})
            dimensions_present = sum(1 for item in coverage.values() if item["present"])
            checks = {
                "successful_pages": len(pages) >= spec.acceptance.minimum_successful_pages,
                "official_source_families": len(families) >= spec.acceptance.minimum_official_source_families,
                "replayable_blocks": len(all_blocks) >= spec.acceptance.minimum_replayable_blocks,
                "dimensions_with_evidence": dimensions_present >= spec.acceptance.minimum_dimensions_with_evidence,
            }
            result = {
                "schema_version": "0.1.0",
                "task_id": str(task_id),
                "spec_id": spec.id,
                "question": spec.question,
                "selected_url_count": len(selected_urls),
                "successful_page_count": len(pages),
                "failed_page_count": len(failures),
                "parsed_block_count": len(all_blocks),
                "official_document_families": families,
                "counterevidence_candidate_domain_count": len(independent_domains),
                "counterevidence_candidate_domains": independent_domains,
                "dimension_coverage": coverage,
                "acceptance_checks": checks,
                "pipeline_acceptance_passed": all(checks.values()),
                "pages": pages,
                "failures": failures,
                "network_trace": {
                    "resolver_events": resolver.events,
                    "connection_attempts": connection_trace,
                },
                "limitations": [
                    "Dimension coverage is keyword-based evidence presence, not claim validation.",
                    "Independent counterevidence is discovered but not fetched until its domains are reviewed and allowlisted.",
                    "Browser acquisition pins the main task host and blocks other network hosts; pages that require third-party assets may fail explicitly.",
                ],
            }
            store.save_json(
                task_id=task_id,
                artifact_kind="pilot_result",
                filename="pilot-result.json",
                value=result,
                sensitivity=spec.sensitivity,
            )
            store.set_task_status(task_id, "review")
            store.append_event(task_id, "pilot.completed", "pilot-runner", {"accepted": result["pipeline_acceptance_passed"]})
            if output_path:
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return result
        except Exception as error:
            store.set_task_status(task_id, "failed")
            store.append_event(task_id, "pilot.failed", "pilot-runner", {"error_type": type(error).__name__})
            raise


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run one task-scoped acquisition validation")
    parser.add_argument("--spec", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--browser-channel", help="Playwright browser channel, for example chrome")
    return parser


def main() -> int:
    args = _parser().parse_args()
    result = asyncio.run(run_pilot(args.spec, args.output, browser_channel=args.browser_channel))
    print(
        json.dumps(
            {
                "task_id": result["task_id"],
                "successful_pages": result["successful_page_count"],
                "parsed_blocks": result["parsed_block_count"],
                "pipeline_acceptance_passed": result["pipeline_acceptance_passed"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
