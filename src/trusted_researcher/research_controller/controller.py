"""Real search/read loop for question-driven research acquisition."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import suppress
import hashlib
import json
import math
import os
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from ..acquisition.browser_fetcher import SafeBrowserFetcher
from ..acquisition.contracts import RenderMode, SearchQuery
from ..acquisition.html_blocks import parse_html_blocks, replay_html_locator
from ..acquisition.hacker_news import fetch_hacker_news_thread, hacker_news_item_id
from ..acquisition.github_connector import github_followup_routes, github_primary_route
from ..acquisition.market_data_routes import derive_market_data_routes
from ..acquisition.official_filing_routes import derive_official_filing_routes
from ..acquisition.http_fetcher import FetchFailure, SafeHTTPFetcher
from ..acquisition.image_extractor import (
    GoogleCloudVisionClient,
    ImageExtractionError,
    extract_image_blocks,
    image_fingerprint,
    replay_image_locators,
)
from ..acquisition.network import create_pinned_async_client
from ..acquisition.office_documents import (
    OfficeExtractionError,
    detect_office_kind,
    extract_office_blocks,
    normalize_office_document,
    replay_office_locator,
)
from ..acquisition.pdf_extractor import (
    PDFExtractionError,
    extract_pdf_blocks,
    replay_pdf_locators,
    select_pdf_locator_replay_sample,
)
from ..acquisition.providers import configured_providers
from ..acquisition.providers.base import ProviderError
from ..acquisition.router import (
    AcquisitionAttempt,
    AcquisitionFailure,
    ContentFetcherRouter,
    assess_evidence_usability,
)
from ..acquisition.security import ResilientHostResolver
from ..acquisition.social_connector import public_social_route
from ..acquisition.social_discovery import configured_social_providers, coverage_balanced_sample
from ..acquisition.structured_documents import normalize_structured_document
from ..acquisition.text_blocks import parse_text_blocks, replay_text_locator
from ..acquisition.urls import normalize_url
from ..environment import load_env_file
from ..llm import DeepSeekProvider
from ..source_quality.classification import registrable_domain
from ..task_store import TaskStore
from .assessment import assess_coverage, build_dynamic_stop_audit, decide_stop
from .contracts import (
    ActionStatus,
    ActionType,
    DimensionCoverage,
    DocumentIdentityAudit,
    DynamicStopAudit,
    EvidenceSource,
    NavigationLead,
    ProviderRuntimeHealth,
    QueryAttempt,
    QueryIntent,
    ResearchAction,
    ResearchPlan,
    ResearchRoundProgress,
    ResearchRunReport,
    ResearchRunSpec,
    StopDecision,
    StopOutcome,
    TemporalAudit,
)
from .navigation_frontier import extract_publication_metadata, rank_navigation_links
from .document_identity import build_document_identity_audit
from .intake import ResearchScopeCard, confirm_scope_card, intake_question
from .planner import plan_research
from .reporting import run_report_closure
from .temporal import (
    derive_temporal_requirement,
    hypothesized_milestones,
    newer_milestones,
    observed_milestones,
    query_checks_latest,
    text_matches_target,
)


_ANNUAL_REPORT_RESULT = re.compile(
    r"annual\s+report|\u5e74\u5ea6\u62a5\u544a|\u5e74\u5ea6\u5831\u544a|\u5e74\u62a5|\u5e74\u5831",
    re.IGNORECASE,
)
_INTERIM_REPORT_RESULT = re.compile(
    r"interim|six\s+months|\u4e2d\u671f|\u516d\u4e2a\u6708|\u516d\u500b\u6708",
    re.IGNORECASE,
)
_RESULT_YEAR = re.compile(r"(?<!\d)(20\d{2})(?!\d)")


def _annual_report_year(value: str) -> int | None:
    """Return the year closest to an explicit annual-report label."""

    annual_matches = list(_ANNUAL_REPORT_RESULT.finditer(value))
    year_matches = list(_RESULT_YEAR.finditer(value))
    if not annual_matches or not year_matches:
        return None
    annual = annual_matches[0]
    nearest = min(
        year_matches,
        key=lambda item: min(abs(item.start() - annual.end()), abs(annual.start() - item.end())),
    )
    return int(nearest.group(0))


@dataclass(slots=True)
class _PooledCandidate:
    url: str
    title: str
    best_rank: int
    providers: set[str] = field(default_factory=set)
    query_ids: set[str] = field(default_factory=set)
    dimension_ids: set[str] = field(default_factory=set)
    intents: set[QueryIntent] = field(default_factory=set)
    discovery_text: str = ""
    topic_keywords: set[str] = field(default_factory=set)
    navigation_hop: int = 0
    navigation_priority: float = 0.0
    discovered_from_urls: set[str] = field(default_factory=set)
    navigation_relations: set[str] = field(default_factory=set)
    discovery_methods: set[str] = field(default_factory=lambda: {"search_provider"})
    temporal_target_match: bool = False
    temporal_target_title_match: bool = False
    image_assets: list[dict[str, Any]] = field(default_factory=list)
    document_year: int | None = None
    social_platforms: set[str] = field(default_factory=set)
    social_authors: set[str] = field(default_factory=set)


@dataclass(slots=True)
class _CandidateProgress:
    """Thread-safe-enough progress state for one event-loop-owned candidate."""

    started_at: float = field(default_factory=time.monotonic)
    last_progress_at: float = field(default_factory=time.monotonic)
    phase: str = "scheduled"
    byte_count: int = 0
    events: list[dict[str, Any]] = field(default_factory=list)
    saved_artifact_ids: list[str] = field(default_factory=list)
    partial_body: bytes = b""
    partial_metadata: dict[str, Any] = field(default_factory=dict)
    cancel_requested: threading.Event = field(default_factory=threading.Event)
    _last_recorded_bytes: int = 0

    def update(self, phase: str, detail: dict[str, object] | None = None) -> None:
        detail = dict(detail or {})
        now = time.monotonic()
        self.last_progress_at = now
        self.phase = phase
        byte_count = detail.get("byte_count")
        if isinstance(byte_count, int):
            self.byte_count = max(self.byte_count, byte_count)
        partial = detail.pop("partial_body", None)
        if isinstance(partial, bytes):
            self.partial_body = partial
            self.partial_metadata = {
                key: value for key, value in detail.items() if key != "chunk_size"
            }
        artifact_id = detail.get("artifact_id")
        if artifact_id and str(artifact_id) not in self.saved_artifact_ids:
            self.saved_artifact_ids.append(str(artifact_id))
        should_record = (
            not self.events
            or phase != self.events[-1]["phase"]
            or self.byte_count - self._last_recorded_bytes >= 262_144
            or phase.endswith(("completed", "cancelled", "timeout", "saved"))
        )
        if should_record:
            public_detail = {
                key: value
                for key, value in detail.items()
                if key not in {"chunk_size"} and not isinstance(value, bytes)
            }
            self.events.append(
                {
                    "elapsed_seconds": round(now - self.started_at, 3),
                    "phase": phase,
                    "detail": public_detail,
                }
            )
            self.events = self.events[-200:]
            self._last_recorded_bytes = self.byte_count

    def snapshot(self) -> dict[str, Any]:
        return {
            "elapsed_seconds": round(time.monotonic() - self.started_at, 3),
            "idle_seconds": round(time.monotonic() - self.last_progress_at, 3),
            "last_phase": self.phase,
            "byte_count": self.byte_count,
            "saved_artifact_ids": self.saved_artifact_ids,
            "partial_byte_count": len(self.partial_body),
            "partial_sha256": (
                hashlib.sha256(self.partial_body).hexdigest() if self.partial_body else None
            ),
            "partial_metadata": self.partial_metadata,
            "events": self.events,
        }


class _CandidateDeadlineExceeded(TimeoutError):
    def __init__(self, code: str, message: str, progress: _CandidateProgress) -> None:
        super().__init__(message)
        self.code = code
        self.progress = progress


async def _await_with_progress_deadlines(
    operation: Awaitable[Any],
    *,
    progress: _CandidateProgress,
    idle_seconds: float,
    hard_seconds: float,
    maximum_progress_extensions: int = 0,
    absolute_hard_seconds: float | None = None,
    cancellation_grace_seconds: float = 5.0,
) -> Any:
    """Renew a bounded work lease on real progress while retaining an absolute ceiling."""

    task = asyncio.create_task(operation)
    lease_deadline = progress.started_at + hard_seconds
    absolute_deadline = progress.started_at + (
        absolute_hard_seconds
        if absolute_hard_seconds is not None
        else hard_seconds * (maximum_progress_extensions + 1)
    )
    extensions_used = 0
    while True:
        now = time.monotonic()
        absolute_remaining = absolute_deadline - now
        hard_remaining = min(lease_deadline - now, absolute_remaining)
        idle_remaining = idle_seconds - (now - progress.last_progress_at)
        if hard_remaining <= 0:
            can_extend = (
                extensions_used < maximum_progress_extensions
                and absolute_remaining > 0
                and idle_remaining > 0
            )
            if can_extend:
                extensions_used += 1
                extension_seconds = min(hard_seconds, absolute_remaining)
                lease_deadline = now + extension_seconds
                last_real_progress_at = progress.last_progress_at
                progress.update(
                    "candidate_progress_lease_extended",
                    {
                        "extension_number": extensions_used,
                        "extension_seconds": round(extension_seconds, 3),
                        "maximum_extensions": maximum_progress_extensions,
                    },
                )
                progress.last_progress_at = last_real_progress_at
                continue
            code = "candidate_hard_deadline_exceeded"
            message = (
                "candidate reached its final bounded work ceiling after "
                f"{extensions_used} progress extension(s)"
            )
            break
        if idle_remaining <= 0:
            code = "candidate_idle_deadline_exceeded"
            message = (
                f"candidate made no observable progress for {idle_seconds:.3f} seconds "
                f"during phase {progress.phase}"
            )
            break
        done, _ = await asyncio.wait(
            {task}, timeout=max(0.01, min(hard_remaining, idle_remaining))
        )
        if done:
            return await task
    progress.cancel_requested.set()
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=max(0.01, cancellation_grace_seconds))
    if task not in done:
        progress.update(
            "candidate_cancellation_stalled",
            {
                "grace_seconds": cancellation_grace_seconds,
                "original_deadline_code": code,
            },
        )
        # A second cancellation interrupts cleanup code that swallowed the
        # first cancellation (observed with pending Playwright route handlers).
        # Do not await it without another bound or the whole research task can
        # hang after its candidate budget has already expired.
        task.cancel()

        def consume_result(completed: asyncio.Task[Any]) -> None:
            with suppress(asyncio.CancelledError, Exception):
                completed.result()

        task.add_done_callback(consume_result)
        raise _CandidateDeadlineExceeded(
            "candidate_cancellation_stalled",
            (
                "candidate exceeded its deadline and did not stop within "
                f"the {cancellation_grace_seconds:.3f}-second cancellation grace"
            ),
            progress,
        )
    with suppress(asyncio.CancelledError, Exception):
        task.result()
    raise _CandidateDeadlineExceeded(code, message, progress)


def _new_action(
    actions: list[ResearchAction],
    action_type: ActionType,
    *,
    round_number: int,
    dimension_id: str | None = None,
    query_id: str | None = None,
    target_url: str | None = None,
    input_artifact_ids: list[UUID] | None = None,
    detail: dict[str, Any] | None = None,
) -> ResearchAction:
    action = ResearchAction(
        sequence=len(actions) + 1,
        action_type=action_type,
        status=ActionStatus.RUNNING,
        round_number=round_number,
        dimension_id=dimension_id,
        query_id=query_id,
        target_url=target_url,
        input_artifact_ids=input_artifact_ids or [],
        detail=detail or {},
    )
    actions.append(action)
    return action


def _finish_action(
    action: ResearchAction,
    status: ActionStatus,
    *,
    output_artifact_ids: list[UUID] | None = None,
    error_code: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    action.status = status
    action.completed_at = datetime.now(UTC)
    action.output_artifact_ids = output_artifact_ids or []
    action.error_code = error_code
    if detail:
        action.detail.update(detail)


def _build_query(plan_query: Any, spec: ResearchRunSpec) -> SearchQuery:
    return SearchQuery(
        id=plan_query.id,
        text=plan_query.text,
        language=spec.language,
        source_intent=plan_query.source_intent,
        vertical=plan_query.search_vertical,
        count=spec.results_per_provider,
        include_domains=plan_query.include_domains,
        exclude_domains=plan_query.exclude_domains,
    )


async def _discover(
    *,
    spec: ResearchRunSpec,
    plan: ResearchPlan,
    plan_artifact_id: UUID,
    store: TaskStore,
    task_id: UUID,
    client: httpx.AsyncClient,
    actions: list[ResearchAction],
) -> tuple[
    list[QueryAttempt],
    dict[str, _PooledCandidate],
    dict[str, set[str]],
    list[str],
    list[str],
]:
    requested = set(spec.enabled_search_providers)
    providers = configured_providers(client, names=requested)
    unavailable_general = sorted(requested - set(providers))
    social_providers: dict[str, Any] = {}
    unavailable_social: dict[str, str] = {}
    social_queries_requested = any(
        not spec.social_source_intent_only or query.source_intent.value == "community"
        for query in plan.queries
    )
    if spec.enable_social_discovery and social_queries_requested:
        social_providers, unavailable_social = configured_social_providers(
            client, general_providers=providers
        )
    attempts: list[QueryAttempt] = []
    pool: dict[str, _PooledCandidate] = {}
    candidate_urls_by_dimension: dict[str, set[str]] = {
        dimension.id: set() for dimension in plan.dimensions
    }
    query_lookup = {query.id: query for query in plan.queries}
    dimension_lookup = {dimension.id: dimension for dimension in plan.dimensions}
    temporal = derive_temporal_requirement(spec.question, spec.temporal_target_terms)
    semaphore = asyncio.Semaphore(8)
    social_candidates: list[Any] = []

    def retryable_provider_error(error: Exception) -> bool:
        if isinstance(error, httpx.TransportError):
            return True
        if isinstance(error, ProviderError):
            return error.status_code == 429 or (
                error.status_code is not None and error.status_code >= 500
            )
        return False

    async def call(query: Any, provider_name: str, provider: Any) -> tuple[Any, Any, ResearchAction, int]:
        action = _new_action(
            actions,
            ActionType.SEARCH,
            round_number=1,
            dimension_id=query.dimension_id,
            query_id=query.id,
            input_artifact_ids=[plan_artifact_id],
            detail={"provider": provider_name, "intent": query.intent.value},
        )
        last_error: Exception | None = None
        for attempt_number in range(1, 4):
            try:
                async with semaphore:
                    response = await provider.search(_build_query(query, spec))
                return response, None, action, attempt_number
            except Exception as error:
                last_error = error
                if attempt_number >= 3 or not retryable_provider_error(error):
                    return None, error, action, attempt_number
                delay = getattr(error, "retry_after_seconds", None)
                await asyncio.sleep(min(float(delay or 0.25 * attempt_number), 2.0))
        assert last_error is not None
        return None, last_error, action, 3

    calls = [
        call(query, provider_name, provider)
        for query in plan.queries
        for provider_name, provider in sorted(providers.items())
    ]
    calls.extend(
        call(query, provider_name, provider)
        for query in plan.queries
        if not spec.social_source_intent_only or query.source_intent.value == "community"
        for provider_name, provider in sorted(social_providers.items())
    )
    responses = await asyncio.gather(*calls)
    for response, error, action, provider_attempt_count in responses:
        provider_name = str(action.detail["provider"])
        query = query_lookup[action.query_id or ""]
        if error is not None:
            code = getattr(error, "code", type(error).__name__)
            status_code = getattr(error, "status_code", None)
            diagnostics = {
                **getattr(error, "diagnostics", {}),
                "provider_attempt_count": provider_attempt_count,
            }
            attempts.append(
                QueryAttempt(
                    round_number=1,
                    query_id=query.id,
                    provider=provider_name,
                    status="failed",
                    error_code=code,
                    status_code=status_code,
                    diagnostics=diagnostics,
                )
            )
            _finish_action(
                action,
                ActionStatus.FAILED,
                error_code=code,
                detail={
                    "status_code": status_code,
                    "error_type": type(error).__name__,
                    "provider_attempt_count": provider_attempt_count,
                },
            )
            store.append_event(
                task_id,
                "research.search.failed",
                "research-controller",
                {
                    "query_id": query.id,
                    "provider": provider_name,
                    "error_code": code,
                    "status_code": status_code,
                },
            )
            continue
        page_value = response.model_dump(mode="json")
        artifact_id, _, _ = store.save_json(
            task_id=task_id,
            artifact_kind="search_provider_response",
            filename=f"search-{query.id}-{provider_name}.json",
            value=page_value,
            sensitivity=spec.sensitivity,
            parent_artifact_id=plan_artifact_id,
        )
        attempts.append(
            QueryAttempt(
                round_number=1,
                query_id=query.id,
                provider=provider_name,
                status="succeeded",
                candidate_count=len(response.candidates),
                artifact_id=artifact_id,
                request_id=response.request_id,
                elapsed_ms=response.elapsed_ms,
                diagnostics={
                    "provider_attempt_count": provider_attempt_count,
                    **response.diagnostics,
                },
            )
        )
        _finish_action(
            action,
            ActionStatus.SUCCEEDED,
            output_artifact_ids=[artifact_id],
            detail={
                "candidate_count": len(response.candidates),
                "provider_attempt_count": provider_attempt_count,
            },
        )
        for candidate in response.candidates:
            try:
                url = normalize_url(candidate.url)
            except ValueError:
                continue
            pooled = pool.setdefault(
                url,
                _PooledCandidate(
                    url=url,
                    title=candidate.title,
                    best_rank=candidate.provider_rank,
                ),
            )
            pooled.best_rank = min(pooled.best_rank, candidate.provider_rank)
            if not pooled.title and candidate.title:
                pooled.title = candidate.title
            pooled.providers.add(provider_name)
            pooled.discovery_text = " ".join(
                item for item in (pooled.discovery_text, candidate.title, candidate.snippet) if item
            )[:4000]
            pooled.query_ids.add(query.id)
            pooled.dimension_ids.add(query.dimension_id)
            pooled.intents.add(query.intent)
            pooled.topic_keywords.update(dimension_lookup[query.dimension_id].keywords)
            pooled.temporal_target_match = pooled.temporal_target_match or text_matches_target(
                pooled.discovery_text, temporal
            )
            pooled.temporal_target_title_match = (
                pooled.temporal_target_title_match
                or text_matches_target(candidate.title, temporal)
            )
            platform = candidate.provider_metadata.get("platform")
            if isinstance(platform, str) and platform:
                social_candidates.append(candidate)
                pooled.social_platforms.add(platform)
                author = candidate.provider_metadata.get("author_id") or candidate.provider_metadata.get("author_handle")
                if author:
                    pooled.social_authors.add(str(author))
            normalized_discovery = re.sub(
                r"(?<=\d)\s+(?=\d)", "", pooled.discovery_text
            )
            if (
                urlsplit(url).path.casefold().endswith(".pdf")
                and _ANNUAL_REPORT_RESULT.search(normalized_discovery)
                and not _INTERIM_REPORT_RESULT.search(normalized_discovery)
            ):
                # Search engines often surface the final filing directly.  It
                # is still only a lead, but classifying the explicit title lets
                # the controller try it before generic pages and announcements.
                pooled.navigation_relations.add("annual_report")
                pooled.navigation_priority = max(pooled.navigation_priority, 92.0)
                result_year = _annual_report_year(normalized_discovery)
                if result_year is not None:
                    pooled.document_year = result_year
            if candidate.source_type_hint == "image_source_page":
                asset_url = candidate.provider_metadata.get("original_image_url")
                if isinstance(asset_url, str) and asset_url:
                    asset = {
                        "url": asset_url,
                        "thumbnail_url": candidate.provider_metadata.get("thumbnail_url"),
                        "width": candidate.provider_metadata.get("image_width"),
                        "height": candidate.provider_metadata.get("image_height"),
                        "provider": provider_name,
                    }
                    if asset not in pooled.image_assets:
                        pooled.image_assets.append(asset)
            candidate_urls_by_dimension[query.dimension_id].add(url)

    social_sampling_artifact_id: UUID | None = None
    if social_candidates:
        social_sample = coverage_balanced_sample(
            social_candidates,
            limit=min(30, max(6, spec.maximum_fetches)),
        )
        selected_social_urls = {normalize_url(item.url) for item in social_sample.selected}
        for url in selected_social_urls:
            if url in pool:
                pool[url].discovery_methods.add("social_coverage_balanced_sample")
                pool[url].navigation_priority = max(pool[url].navigation_priority, 74.0)
        social_sampling_artifact_id, _, _ = store.save_json(
            task_id=task_id,
            artifact_kind="social_sampling_audit",
            filename="social-sampling-audit.json",
            value={
                "diagnostics": social_sample.diagnostics,
                "selected": [
                    {
                        "id": str(item.id),
                        "url": item.url,
                        "provider": item.provider,
                        "published_at_hint": item.published_at_hint,
                        "platform": item.provider_metadata.get("platform"),
                        "author_id": item.provider_metadata.get("author_id"),
                    }
                    for item in social_sample.selected
                ],
            },
            sensitivity=spec.sensitivity,
            parent_artifact_id=plan_artifact_id,
        )

    for query in plan.queries:
        for provider_name in unavailable_general:
            attempts.append(
                QueryAttempt(
                    round_number=1,
                    query_id=query.id,
                    provider=provider_name,
                    status="unavailable",
                    error_code="provider_not_configured",
                )
            )
        if not spec.social_source_intent_only or query.source_intent.value == "community":
            for provider_name, reason in sorted(unavailable_social.items()):
                attempts.append(
                    QueryAttempt(
                        round_number=1,
                        query_id=query.id,
                        provider=provider_name,
                        status="unavailable",
                        error_code=reason,
                    )
                )
    store.save_json(
        task_id=task_id,
        artifact_kind="query_memory",
        filename="query-memory-round-1.json",
        value={
            "queries": [query.model_dump(mode="json") for query in plan.queries],
            "attempts": [attempt.model_dump(mode="json") for attempt in attempts],
            "unique_candidate_count": len(pool),
            "snippet_policy": "discovery_only_never_evidence",
            "social_sampling_artifact_id": (
                str(social_sampling_artifact_id) if social_sampling_artifact_id else None
            ),
        },
        sensitivity=spec.sensitivity,
        parent_artifact_id=plan_artifact_id,
    )
    configured = sorted({*providers, *social_providers})
    unavailable = sorted({*unavailable_general, *unavailable_social})
    return attempts, pool, candidate_urls_by_dimension, configured, unavailable


def _inject_subject_seeds(
    *,
    spec: ResearchRunSpec,
    plan: ResearchPlan,
    pool: dict[str, _PooledCandidate],
    candidate_urls_by_dimension: dict[str, set[str]],
) -> None:
    """Add deterministic official entry points when search indexes are incomplete.

    The seeds do not count as evidence.  They merely ensure that a configured
    official site can be navigated even when a provider returns only adjacent
    files or third-party pages for a particular run.
    """

    if not spec.subject_domains or not plan.dimensions:
        return
    for configured_domain in spec.subject_domains:
        domain = configured_domain.casefold().strip().rstrip(".")
        if not domain:
            continue
        domain_parts = [
            part
            for part in domain.split(".")
            if part not in {"www", "news", "com", "org", "net", "gov", "cn", "kr", "co"}
        ]
        entity_token = re.sub(r"[^a-z0-9]+", "", domain_parts[0]) if domain_parts else ""
        related_dimensions = []
        for dimension in plan.dimensions:
            directly_scoped = any(
                any(
                    domain == root or domain.endswith(f".{root}") or root.endswith(f".{domain}")
                    for root in query.include_domains
                )
                for query in dimension.queries
            )
            dimension_text = re.sub(
                r"[^a-z0-9]+",
                "",
                " ".join(
                    [dimension.label, dimension.research_goal, *dimension.keywords]
                ).casefold(),
            )
            entity_scoped = len(entity_token) >= 4 and entity_token in dimension_text
            if directly_scoped or entity_scoped:
                related_dimensions.append(dimension)
        if not related_dimensions:
            continue
        related_dimension_ids = {dimension.id for dimension in related_dimensions}
        related_support_query_ids = {
            query.id
            for dimension in related_dimensions
            for query in dimension.queries
            if query.intent == QueryIntent.SUPPORT
        }
        related_topic_keywords = {
            keyword for dimension in related_dimensions for keyword in dimension.keywords
        }
        for url, priority, relation in (
            (f"https://{domain}/", 65.0, "official_seed"),
            (f"https://{domain}/sitemap.xml", 45.0, "site_structure_seed"),
        ):
            try:
                normalized = normalize_url(url)
            except ValueError:
                continue
            candidate = pool.setdefault(
                normalized,
                _PooledCandidate(
                    url=normalized,
                    title=f"Configured official entry point: {domain}",
                    best_rank=1000,
                    discovery_methods=set(),
                ),
            )
            candidate.query_ids.update(related_support_query_ids)
            candidate.dimension_ids.update(related_dimension_ids)
            candidate.intents.add(QueryIntent.SUPPORT)
            candidate.topic_keywords.update(related_topic_keywords)
            candidate.providers.add("configured_seed")
            candidate.discovery_methods.add("configured_subject_seed")
            candidate.navigation_relations.add(relation)
            candidate.navigation_priority = max(candidate.navigation_priority, priority)
            candidate.discovery_text = " ".join(
                item
                for item in (
                    candidate.discovery_text,
                    domain,
                    *(dimension.label for dimension in related_dimensions),
                    *(dimension.research_goal for dimension in related_dimensions),
                )
                if item
            )[:4000]
            for dimension_id in related_dimension_ids:
                candidate_urls_by_dimension.setdefault(dimension_id, set()).add(normalized)


def _inject_market_data_seeds(
    *,
    spec: ResearchRunSpec,
    plan: ResearchPlan,
    pool: dict[str, _PooledCandidate],
    candidate_urls_by_dimension: dict[str, set[str]],
) -> None:
    """Add deterministic price-history APIs for explicit exchange identifiers."""

    routes = derive_market_data_routes(
        spec.question,
        as_of=spec.as_of,
        subject_entities=spec.subject_entities,
    )
    if not routes:
        return
    price_markers = {
        "share price", "stock price", "price history", "historical price", "drawdown",
        "股价", "股票价格", "历史价格", "涨跌", "回撤", "峰值", "谷值",
    }
    for route in routes:
        related_dimensions = []
        for dimension in plan.dimensions:
            corpus = " ".join(
                [dimension.label, dimension.research_goal, *dimension.keywords]
            ).casefold()
            identifier_match = (
                route.identifier.casefold() in corpus
                or route.symbol.casefold() in corpus
            )
            price_match = any(marker in corpus for marker in price_markers)
            if identifier_match or price_match:
                related_dimensions.append(dimension)
        if not related_dimensions:
            continue
        normalized = normalize_url(route.url)
        candidate = pool.setdefault(
            normalized,
            _PooledCandidate(
                url=normalized,
                title=f"{route.symbol} structured daily market price history",
                best_rank=0,
                navigation_priority=99.0,
                discovery_text=(
                    f"{route.exchange}:{route.identifier} {route.symbol} share price stock price "
                    f"股价 历史价格 峰值 谷值 回撤 {route.start_date} {route.end_date}"
                ),
                discovery_methods=set(),
            ),
        )
        candidate.providers.add(route.provider)
        candidate.discovery_methods.add("deterministic_market_data_route")
        candidate.navigation_relations.add("structured_market_history")
        candidate.navigation_priority = max(candidate.navigation_priority, 99.0)
        for dimension in related_dimensions:
            candidate.dimension_ids.add(dimension.id)
            candidate.topic_keywords.update(dimension.keywords)
            price_queries = [
                query
                for query in dimension.queries
                if query.intent in {QueryIntent.SUPPORT, QueryIntent.CHANGE_HISTORY}
            ]
            candidate.query_ids.update(query.id for query in price_queries)
            candidate.intents.update(query.intent for query in price_queries)
            candidate_urls_by_dimension.setdefault(dimension.id, set()).add(normalized)


def _inject_official_filing_seeds(
    *,
    spec: ResearchRunSpec,
    plan: ResearchPlan,
    pool: dict[str, _PooledCandidate],
    candidate_urls_by_dimension: dict[str, set[str]],
    observed_texts: list[str] | tuple[str, ...] = (),
) -> int:
    """Add exchange status APIs and identifiers discovered by earlier hops."""

    routes = derive_official_filing_routes(
        question=spec.question,
        subject_entities=spec.subject_entities,
        as_of=spec.as_of,
        observed_texts=observed_texts,
    )
    if not routes:
        return 0
    markers = {
        "上市", "发行", "招股", "注册", "披露", "公告", "ipo", "listing",
        "prospectus", "filing", "event status", "latest update", "事件状态",
        "最新进展",
    }
    related_dimensions = [
        dimension
        for dimension in plan.dimensions
        if any(
            marker in " ".join(
                [dimension.label, dimension.research_goal, *dimension.keywords]
            ).casefold()
            for marker in markers
        )
    ]
    if not related_dimensions:
        related_dimensions = plan.dimensions[:1]
    added = 0
    for route in routes:
        normalized = normalize_url(route.url)
        if normalized not in pool:
            added += 1
        candidate = pool.setdefault(
            normalized,
            _PooledCandidate(
                url=normalized,
                title=route.label,
                best_rank=0,
                navigation_priority=route.priority,
                discovery_text=f"{route.label} official issuance listing status files latest",
                discovery_methods=set(),
            ),
        )
        candidate.providers.add(f"official_{route.exchange}_connector")
        candidate.discovery_methods.add(route.kind)
        candidate.navigation_relations.add("official_issuance_listing_status")
        candidate.navigation_priority = max(candidate.navigation_priority, route.priority)
        for dimension in related_dimensions:
            candidate.dimension_ids.add(dimension.id)
            candidate.topic_keywords.update(dimension.keywords)
            relevant_queries = [
                query
                for query in dimension.queries
                if query.intent in {QueryIntent.SUPPORT, QueryIntent.CHANGE_HISTORY}
            ]
            candidate.query_ids.update(query.id for query in relevant_queries)
            candidate.intents.update(query.intent for query in relevant_queries)
            candidate_urls_by_dimension.setdefault(dimension.id, set()).add(normalized)
    return added


def _select_candidates(
    pool: dict[str, _PooledCandidate],
    *,
    visited: set[str],
    selected_pairs: set[tuple[str, QueryIntent]],
    selected_domains: set[str],
    dimension_keywords: dict[str, list[str]],
    limit: int,
    dimension_fetch_counts: dict[str, int] | None = None,
    preferred_domains: set[str] | None = None,
    temporal_target_already_observed: bool = False,
) -> list[_PooledCandidate]:
    remaining = [candidate for url, candidate in pool.items() if url not in visited]
    selected: list[_PooledCandidate] = []
    provisional_pairs = set(selected_pairs)
    provisional_domains = set(selected_domains)
    preferred_domains = preferred_domains or set()
    dimension_fetch_counts = dimension_fetch_counts or {}
    generic_keywords = {
        "annual report", "report", "pdf", "official", "financial", "document", "download",
        "\u5e74\u62a5", "\u5e74\u5ea6\u62a5\u544a", "\u62a5\u544a", "\u5b98\u65b9", "\u8d22\u52a1", "\u6587\u6863", "\u4e0b\u8f7d",
    }
    while remaining and len(selected) < limit:
        def score(candidate: _PooledCandidate) -> tuple:
            uncovered = sum(
                (dimension_id, intent) not in provisional_pairs
                for dimension_id in candidate.dimension_ids
                for intent in candidate.intents
            )
            domain = registrable_domain(candidate.url)
            discovery_text = candidate.discovery_text.casefold()
            relevance = sum(
                keyword.casefold() in discovery_text
                for dimension_id in candidate.dimension_ids
                for keyword in dimension_keywords.get(dimension_id, [])
            )
            specific_relevance = sum(
                keyword.casefold() in discovery_text
                for dimension_id in candidate.dimension_ids
                for keyword in dimension_keywords.get(dimension_id, [])
                if keyword.casefold() not in generic_keywords
                and len("".join(keyword.split())) >= 3
            )
            preferred = any(
                domain == preferred_domain or domain.endswith(f".{preferred_domain}")
                for preferred_domain in preferred_domains
            )
            # A post-search frontier must not monopolize the fetch budget.  Only
            # navigation nodes that directly advance the requested object (for
            # example the document hub or the requested annual report) outrank
            # an uncovered search path.  Archive PDFs and generic related pages
            # remain discoverable, but cannot crowd out an exchange-hosted or
            # otherwise independent candidate from a still-uncovered dimension.
            advances_requested_object = bool(
                candidate.navigation_relations
                & {
                    "target_event",
                    "annual_report",
                    "document_hub",
                    "structured_market_history",
                }
            )
            least_covered_dimension = min(
                (dimension_fetch_counts.get(item, 0) for item in candidate.dimension_ids),
                default=0,
            )
            return (
                int(candidate.temporal_target_title_match and not temporal_target_already_observed),
                int(candidate.temporal_target_match and not temporal_target_already_observed),
                -least_covered_dimension,
                int(advances_requested_object),
                uncovered,
                int(preferred),
                int(specific_relevance > 0),
                specific_relevance,
                relevance,
                int(candidate.navigation_priority >= 80),
                int(candidate.navigation_priority),
                candidate.document_year or 0,
                int(domain not in provisional_domains),
                len(candidate.providers),
                -candidate.best_rank,
                candidate.url,
            )

        chosen = max(remaining, key=score)
        remaining.remove(chosen)
        selected.append(chosen)
        provisional_domains.add(registrable_domain(chosen.url))
        provisional_pairs.update(
            (dimension_id, intent)
            for dimension_id in chosen.dimension_ids
            for intent in chosen.intents
        )
    return selected


def _runtime_unavailable_providers(
    configured: list[str], query_attempts: list[QueryAttempt]
) -> list[str]:
    """Report providers that were configured but never succeeded in this run."""

    attempts_by_provider: dict[str, list[QueryAttempt]] = {
        provider: [] for provider in configured
    }
    for attempt in query_attempts:
        attempts_by_provider.setdefault(attempt.provider, []).append(attempt)
    return sorted(
        provider
        for provider, attempts in attempts_by_provider.items()
        if attempts and not any(attempt.status == "succeeded" for attempt in attempts)
    )


def _provider_runtime_health(
    configured: list[str], query_attempts: list[QueryAttempt]
) -> list[ProviderRuntimeHealth]:
    health: list[ProviderRuntimeHealth] = []
    for provider in sorted(configured):
        attempts = [item for item in query_attempts if item.provider == provider]
        effective = [item for item in attempts if item.status != "deduplicated"]
        succeeded = sum(item.status == "succeeded" for item in effective)
        failed = sum(item.status in {"failed", "unavailable"} for item in effective)
        errors: dict[str, int] = {}
        for item in effective:
            if item.error_code:
                errors[item.error_code] = errors.get(item.error_code, 0) + 1
        if not effective or succeeded == 0:
            state = "unavailable"
        elif failed:
            state = "degraded"
        else:
            state = "healthy"
        health.append(
            ProviderRuntimeHealth(
                provider=provider,
                state=state,
                attempt_count=len(effective),
                succeeded_count=succeeded,
                failed_count=failed,
                zero_candidate_count=errors.get("zero_candidates", 0),
                success_rate=(succeeded / len(effective) if effective else 0.0),
                error_codes=errors,
            )
        )
    return health


def _merge_navigation_leads(
    *,
    pool: dict[str, _PooledCandidate],
    leads: list[NavigationLead],
    candidate_urls_by_dimension: dict[str, set[str]],
    maximum_candidates: int,
) -> int:
    """Merge acquired-page links into the live frontier without promoting them to evidence."""

    added = 0
    def alias_key(value: str) -> str:
        parts = urlsplit(value)
        host = (parts.hostname or "").casefold().rstrip(".")
        if host.startswith("www."):
            host = host[4:]
        port = parts.port
        authority = host if port is None else f"{host}:{port}"
        path = parts.path or "/"
        return f"{parts.scheme.casefold()}://{authority}{path}?{parts.query}"

    existing_by_alias = {alias_key(url): url for url in pool}
    existing_navigation_urls = {
        url for url, candidate in pool.items() if "page_link" in candidate.discovery_methods
    }
    for lead in leads:
        existing_url = existing_by_alias.get(alias_key(lead.url))
        if existing_url is not None and existing_url != lead.url:
            lead.url = existing_url
            lead.reasons.append("www_alias_deduplicated")
        if lead.url not in pool and len(existing_navigation_urls) >= maximum_candidates:
            continue
        candidate = pool.get(lead.url)
        if candidate is None:
            candidate = _PooledCandidate(
                url=lead.url,
                title=lead.anchor_text,
                best_rank=999,
                navigation_hop=lead.hop,
                discovery_methods=set(),
            )
            pool[lead.url] = candidate
            existing_by_alias[alias_key(lead.url)] = lead.url
            existing_navigation_urls.add(lead.url)
            added += 1
        candidate.query_ids.update(lead.query_ids)
        candidate.dimension_ids.update(lead.dimension_ids)
        candidate.intents.update(lead.intents)
        candidate.topic_keywords.update(lead.topic_keywords)
        candidate.providers.add("navigation")
        candidate.discovery_methods.add("page_link")
        candidate.discovered_from_urls.add(lead.from_url)
        candidate.navigation_relations.add(lead.relation)
        candidate.navigation_hop = min(
            candidate.navigation_hop if candidate.discovery_methods - {"search_provider"} else lead.hop,
            lead.hop,
        )
        candidate.navigation_priority = max(candidate.navigation_priority, lead.priority)
        if lead.document_year is not None:
            candidate.document_year = max(candidate.document_year or 0, lead.document_year)
        candidate.discovery_text = " ".join(
            item for item in (candidate.discovery_text, lead.anchor_text, lead.url) if item
        )[:4000]
        candidate.temporal_target_match = (
            candidate.temporal_target_match or lead.relation == "target_event"
        )
        candidate.temporal_target_title_match = (
            candidate.temporal_target_title_match
            or (
                lead.relation == "target_event"
                and bool(lead.anchor_text.strip())
            )
        )
        for dimension_id in lead.dimension_ids:
            candidate_urls_by_dimension.setdefault(dimension_id, set()).add(lead.url)
    return added


def _navigation_lead_is_obligation(
    lead: NavigationLead,
    *,
    temporal_audit: TemporalAudit,
    document_identity_audit: DocumentIdentityAudit,
) -> bool:
    """Promote a lead to a blocking obligation only after evidence establishes the need.

    A page may expose dozens of adjacent filings, archive documents, canonical
    hints, or version links.  Discovery makes those useful candidates, but it
    does not make every intermediate node mandatory.
    """

    if lead.relation == "target_event":
        return bool(temporal_audit.target_terms) and not temporal_audit.target_event_found
    if document_identity_audit.required_document_type is not None:
        return lead.relation in {
            "annual_report",
            "document_download",
            "document_hub",
            "version_history",
        }
    if lead.relation == "version_history":
        return (
            temporal_audit.latest_update_required
            and not temporal_audit.latest_update_fresh
        )
    return False


def _build_temporal_audit(
    *,
    spec: ResearchRunSpec,
    plan: ResearchPlan,
    query_attempts: list[QueryAttempt],
    evidence_sources: list[EvidenceSource],
    block_texts_by_url: dict[str, list[str]],
) -> TemporalAudit:
    requirement = derive_temporal_requirement(spec.question, spec.temporal_target_terms)
    target_query_ids = {
        query.id for query in plan.queries if query.temporal_role == "target_event"
    }
    latest_query_ids = {
        query.id
        for query in plan.queries
        if query.temporal_role == "latest_update" or query_checks_latest(query.text)
    }
    latest_query_ids_by_dimension = {
        dimension.id: {
            query.id
            for query in dimension.queries
            if query.temporal_role == "latest_update" or query_checks_latest(query.text)
        }
        for dimension in plan.dimensions
    }
    latest_query_ids_by_dimension = {
        dimension_id: query_ids
        for dimension_id, query_ids in latest_query_ids_by_dimension.items()
        if query_ids
    }
    # The planner can establish a current-state obligation for a particular
    # dimension even when the user's wording does not literally contain
    # "latest".  Derive applicability from the materialized plan before the
    # early return, otherwise those planned checks become silently inert.
    latest_required = spec.require_latest_update_check and bool(
        latest_query_ids_by_dimension
    )
    if not requirement.active and not latest_required:
        return TemporalAudit()
    successful_queries = {
        attempt.query_id for attempt in query_attempts if attempt.status == "succeeded"
    }
    fetched_query_ids = {
        query_id
        for source in evidence_sources
        if source.status == "fetched" and source.replayable_block_count > 0
        for query_id in source.query_ids
    }
    all_texts = [text for texts in block_texts_by_url.values() for text in texts]
    target_found = any(text_matches_target(text, requirement) for text in all_texts)
    official_target_required = any(
        marker in spec.question.casefold()
        for marker in ("\u5b98\u65b9\u539f\u6587", "\u5b98\u65b9\u5168\u6587", "official original", "official source")
    )
    target_official_found = any(
        source.status == "fetched"
        and source.replayable_block_count > 0
        and any(
            source.registrable_domain == domain
            or source.registrable_domain.endswith(f".{domain}")
            for domain in spec.subject_domains
        )
        and text_matches_target(source.document_identity_label or "", requirement)
        and any(
            text_matches_target(text, requirement)
            for text in block_texts_by_url.get(source.requested_url, [])
        )
        for source in evidence_sources
    )
    latest_attempted = bool(latest_query_ids & successful_queries)
    latest_checked_dimensions = sorted(
        dimension_id
        for dimension_id, query_ids in latest_query_ids_by_dimension.items()
        if query_ids & successful_queries and query_ids & fetched_query_ids
    )
    latest_required_dimensions = sorted(latest_query_ids_by_dimension)
    latest_checked = bool(latest_required_dimensions) and (
        latest_checked_dimensions == latest_required_dimensions
    )
    question_lower = spec.question.casefold()
    newer_required = any(
        marker in question_lower
        for marker in (
            "\u6b64\u540e", "\u6b64\u5f8c", "\u4e4b\u540e", "\u4e4b\u5f8c", "\u66f4\u65b0\u7684",
            "\u6700\u65b0\u91cc\u7a0b\u7891", "\u6700\u65b0\u91cc\u7a0b\u7891", "\u2192",
            "after", "subsequent", "newer milestone",
        )
    )
    latest_dates_by_dimension: dict[str, set[date]] = {
        dimension_id: set() for dimension_id in latest_required_dimensions
    }
    for dimension_id, dimension_query_ids in latest_query_ids_by_dimension.items():
        dated_sources = [
            source
            for source in evidence_sources
            if source.status == "fetched"
            and source.replayable_block_count > 0
            and dimension_id in source.dimension_ids
            and bool(dimension_query_ids.intersection(source.query_ids))
        ]
        for source in dated_sources:
            date_inputs = [
                source.published_at or "",
                source.updated_at or "",
                source.final_url or source.requested_url,
                *block_texts_by_url.get(source.requested_url, [])[:30],
            ]
            for value in date_inputs:
                for match in re.finditer(
                    r"(?<!\d)(20\d{2})\s*[-./\u5e74]\s*(\d{1,2})\s*[-./\u6708]\s*(\d{1,2})(?:\u65e5)?(?!\d)",
                    value,
                ):
                    try:
                        parsed = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
                    except ValueError:
                        continue
                    if parsed <= spec.as_of:
                        latest_dates_by_dimension[dimension_id].add(parsed)
                for match in re.finditer(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)", value):
                    try:
                        parsed = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
                    except ValueError:
                        continue
                    if parsed <= spec.as_of:
                        latest_dates_by_dimension[dimension_id].add(parsed)
    latest_dates = {
        value for values in latest_dates_by_dimension.values() for value in values
    }
    latest_fresh_dimensions = sorted(
        dimension_id
        for dimension_id, values in latest_dates_by_dimension.items()
        if values
        and 0 <= (spec.as_of - max(values)).days <= spec.latest_update_max_age_days
    )
    latest_missing_dimensions = sorted(
        set(latest_required_dimensions) - set(latest_fresh_dimensions)
    )
    latest_fresh = bool(latest_required_dimensions) and not latest_missing_dimensions
    hypothesis_numbers = hypothesized_milestones(spec.question, requirement)
    observed_numbers = observed_milestones(all_texts, requirement)
    if target_found and requirement.target_number is not None:
        observed_numbers = sorted({*observed_numbers, requirement.target_number})
    checked_hypotheses: list[int] = []
    for value in hypothesis_numbers:
        hypothesis_query_ids = {
            query.id
            for query in plan.queries
            if str(value) in re.sub(r"[\s,，]", "", query.text)
        }
        if (
            hypothesis_query_ids & successful_queries
            and hypothesis_query_ids & fetched_query_ids
        ):
            checked_hypotheses.append(value)
    unconfirmed_hypotheses = sorted(
        set(checked_hypotheses) - set(observed_numbers)
    )
    unchecked_hypotheses = sorted(
        set(hypothesis_numbers) - set(checked_hypotheses)
    )
    return TemporalAudit(
        target_terms=list(requirement.target_terms),
        target_number=requirement.target_number,
        unit=requirement.unit,
        target_query_attempted=bool(target_query_ids & successful_queries),
        target_event_found=target_found,
        official_target_event_required=official_target_required,
        target_event_official_found=target_official_found,
        latest_update_query_attempted=latest_attempted,
        latest_update_required=latest_required,
        latest_update_checked=latest_checked,
        latest_update_fresh=latest_fresh,
        latest_evidence_dates=[value.isoformat() for value in sorted(latest_dates)],
        latest_required_dimension_ids=latest_required_dimensions,
        latest_checked_dimension_ids=latest_checked_dimensions,
        latest_fresh_dimension_ids=latest_fresh_dimensions,
        latest_missing_dimension_ids=latest_missing_dimensions,
        latest_evidence_dates_by_dimension={
            dimension_id: [value.isoformat() for value in sorted(values)]
            for dimension_id, values in latest_dates_by_dimension.items()
        },
        freshness_window_days=spec.latest_update_max_age_days,
        newer_event_required=newer_required,
        hypothesized_milestones=hypothesis_numbers,
        observed_milestones=observed_numbers,
        checked_milestone_hypotheses=checked_hypotheses,
        unconfirmed_milestone_hypotheses=unconfirmed_hypotheses,
        unchecked_milestone_hypotheses=unchecked_hypotheses,
        newer_milestones=newer_milestones(all_texts, requirement),
    )


def _apply_document_navigation_policy(question: str, leads: list[NavigationLead]) -> None:
    """Keep adjacent files discoverable while reserving fetch priority for the requested type."""

    if "\u6700\u65b0" in question or "latest" in question.casefold():
        annual_years = [
            lead.document_year
            for lead in leads
            if lead.relation == "annual_report" and lead.document_year is not None
        ]
        if annual_years:
            latest_annual_year = max(annual_years)
            for lead in leads:
                if (
                    lead.relation == "annual_report"
                    and lead.document_year is not None
                    and lead.document_year < latest_annual_year
                ):
                    lead.relation = "annual_report_archive"
                    # Historical reports are useful only after the requested
                    # latest document and independent/equivalent routes have
                    # been attempted.  A low frontier priority prevents them
                    # consuming the bounded acquisition budget prematurely.
                    lead.priority = min(lead.priority, 40.0)
                    lead.reasons.append("older_than_latest_offered_annual_report")
    if re.search(
        r"annual\s+report|\u5e74\u5ea6\u62a5\u544a|\u5e74\u5ea6\u5831\u544a|\u5e74\u62a5|\u5e74\u5831",
        question,
        re.IGNORECASE,
    ):
        for lead in leads:
            if lead.relation == "document_download":
                lead.relation = "adjacent_document"
                lead.priority = min(lead.priority, 55.0)
                lead.reasons.append("not_the_requested_annual_report_type")


def _extension(content_type: str, body: bytes) -> str:
    if body.startswith(b"%PDF-") or content_type == "application/pdf":
        return "pdf"
    if "html" in content_type:
        return "html"
    if content_type in {"text/markdown", "text/x-markdown"}:
        return "md"
    if content_type.startswith("text/"):
        return "txt"
    if content_type.startswith("image/"):
        subtype = content_type.split("/", 1)[1].split("+", 1)[0]
        return "jpg" if subtype == "jpeg" else subtype
    office_kind = detect_office_kind(body, content_type)
    if office_kind:
        return office_kind
    return "bin"


def _is_structured_content(content_type: str, body: bytes) -> bool:
    normalized = content_type.split(";", 1)[0].casefold()
    return (
        normalized in {
            "application/json",
            "application/xml",
            "text/xml",
            "application/rss+xml",
            "application/atom+xml",
        }
        or normalized.endswith("+json")
        or normalized.endswith("+xml")
        or (normalized == "application/octet-stream" and body.lstrip().startswith((b"{", b"[", b"<")))
    )


def _image_metadata(body: bytes, content_type: str) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "content_type": content_type,
        "byte_count": len(body),
        "evidence_policy": "stored_visual_asset_not_textual_evidence",
    }
    try:
        from io import BytesIO
        from PIL import Image

        with Image.open(BytesIO(body)) as image:
            metadata.update(
                {
                    "format": image.format,
                    "width": image.width,
                    "height": image.height,
                    "mode": image.mode,
                }
            )
    except (ImportError, OSError, ValueError):
        metadata["dimensions_available"] = False
    return metadata


async def _fetch_hacker_news_candidate(
    candidate: _PooledCandidate,
    *,
    index: int,
    spec: ResearchRunSpec,
    store: TaskStore,
    task_id: UUID,
    client: httpx.AsyncClient,
    resolver: ResilientHostResolver,
) -> tuple[EvidenceSource, list[str], list[UUID], list[NavigationLead]]:
    thread = await fetch_hacker_news_thread(
        candidate.url,
        client=client,
        resolver=resolver,
    )
    robots_id, _, _ = store.save_artifact(
        task_id=task_id,
        artifact_kind="robots_txt",
        filename=f"research-{index:03d}-hn-api-robots.txt",
        data=thread.robots.body,
        content_type="text/plain",
        sensitivity=spec.sensitivity,
        source_url=thread.robots.robots_url,
    )
    raw_id, _, raw_digest = store.save_artifact(
        task_id=task_id,
        artifact_kind="raw_api_response",
        filename=f"research-{index:03d}-hacker-news-thread.json",
        data=thread.raw_json,
        content_type="application/json",
        sensitivity=spec.sensitivity,
        source_url=thread.api_root_url,
        access_policy={"audience": "task_members", "raw_visible": True},
    )
    document_id, _, document_digest = store.save_artifact(
        task_id=task_id,
        artifact_kind="normalized_api_document",
        filename=f"research-{index:03d}-hacker-news-thread.md",
        data=thread.markdown,
        content_type="text/markdown",
        sensitivity=spec.sensitivity,
        source_url=candidate.url,
        parent_artifact_id=raw_id,
        access_policy={"audience": "task_members", "raw_visible": True},
    )
    blocks = parse_text_blocks(
        thread.markdown,
        source_id=candidate.url,
        artifact_id=document_id,
        parser_version="hn-firebase-0.1.0",
    )
    replay_passed = sum(
        replay_text_locator(thread.markdown, block.locator).matched for block in blocks
    )
    parsed_id, _, _ = store.save_json(
        task_id=task_id,
        artifact_kind="parsed_blocks",
        filename=f"research-{index:03d}-hacker-news-blocks.json",
        value=[block.model_dump(mode="json") for block in blocks],
        sensitivity=spec.sensitivity,
        source_url=candidate.url,
        parent_artifact_id=document_id,
        access_policy={"audience": "task_members", "raw_visible": True},
    )
    metadata_id, _, _ = store.save_json(
        task_id=task_id,
        artifact_kind="research_fetch_metadata",
        filename=f"research-{index:03d}-hacker-news-fetch.json",
        value={
            "connector": "hacker-news-firebase",
            "connector_version": "0.1.0",
            "requested_url": candidate.url,
            "api_root_url": thread.api_root_url,
            "query_ids": sorted(candidate.query_ids),
            "dimension_ids": sorted(candidate.dimension_ids),
            "intents": sorted(item.value for item in candidate.intents),
            "raw_api_artifact_id": str(raw_id),
            "raw_api_sha256": raw_digest,
            "normalized_document_artifact_id": str(document_id),
            "normalized_document_sha256": document_digest,
            "parsed_blocks_artifact_id": str(parsed_id),
            "item_count": thread.item_count,
            "comment_count": thread.comment_count,
            "failed_item_ids": list(thread.failed_item_ids),
            "truncated": thread.truncated,
            "locator_replay_passed": replay_passed,
            "locator_replay_total": len(blocks),
            "robots_artifact_id": str(robots_id),
            "robots_decision": thread.robots.decision,
        },
        sensitivity=spec.sensitivity,
        source_url=candidate.url,
        parent_artifact_id=document_id,
    )
    return (
        EvidenceSource(
            requested_url=candidate.url,
            final_url=thread.api_root_url,
            registrable_domain=registrable_domain(candidate.url),
            query_ids=sorted(candidate.query_ids),
            dimension_ids=sorted(candidate.dimension_ids),
            intents=sorted(candidate.intents, key=lambda item: item.value),
            status="fetched" if replay_passed else "failed",
            content_type="text/markdown",
            render_mode="api",
            raw_artifact_id=raw_id,
            parsed_blocks_artifact_id=parsed_id,
            replayable_block_count=replay_passed,
            error_code=None if replay_passed else "locator_replay_failed",
            navigation_hop=candidate.navigation_hop,
            discovered_from_urls=sorted(candidate.discovered_from_urls),
            navigation_relations=sorted(candidate.navigation_relations),
            discovery_methods=sorted(candidate.discovery_methods),
        ),
        [block.normalized_text for block in blocks],
        [robots_id, raw_id, document_id, parsed_id, metadata_id],
        [],
    )


async def _fetch_candidate(
    candidate: _PooledCandidate,
    *,
    index: int,
    spec: ResearchRunSpec,
    store: TaskStore,
    task_id: UUID,
    client: httpx.AsyncClient,
    resolver: ResilientHostResolver,
    browser_channel: str | None,
    progress_callback: Callable[[str, dict[str, object]], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> tuple[EvidenceSource, list[str], list[UUID], list[NavigationLead]]:
    progress_callback = progress_callback or (lambda _phase, _detail: None)
    progress_callback("candidate_fetch_started", {"url": candidate.url})
    domain = registrable_domain(candidate.url)
    if hacker_news_item_id(candidate.url) is not None:
        try:
            return await _fetch_hacker_news_candidate(
                candidate,
                index=index,
                spec=spec,
                store=store,
                task_id=task_id,
                client=client,
                resolver=resolver,
            )
        except (FetchFailure, httpx.HTTPError, ValueError) as error:
            return (
                EvidenceSource(
                    requested_url=candidate.url,
                    registrable_domain=domain,
                    query_ids=sorted(candidate.query_ids),
                    dimension_ids=sorted(candidate.dimension_ids),
                    intents=sorted(candidate.intents, key=lambda item: item.value),
                    status="failed",
                    error_code=getattr(error, "code", type(error).__name__),
                    error=str(error)[:1000],
                    navigation_hop=candidate.navigation_hop,
                    discovered_from_urls=sorted(candidate.discovered_from_urls),
                    navigation_relations=sorted(candidate.navigation_relations),
                    discovery_methods=sorted(candidate.discovery_methods),
                ),
                [],
                [],
                [],
            )
    github_route = github_primary_route(candidate.url)
    social_route = public_social_route(candidate.url)
    connector_route = github_route or social_route
    target_url = connector_route.url if connector_route else candidate.url
    target_domain = registrable_domain(target_url)
    host = (urlsplit(target_url).hostname or "").lower().rstrip(".")
    # A provider can still return an issuer's retired domain after an official
    # migration.  Permit redirects only to domains explicitly configured for
    # this task; arbitrary cross-domain redirects remain blocked.
    allowed_domains = {
        item
        for item in {target_domain, host, *spec.subject_domains}
        if item
    }
    static = SafeHTTPFetcher(
        client,
        allowed_domains=allowed_domains,
        max_bytes=50_000_000,
        max_transient_retries=5,
        # The controller owns idle/lease/absolute deadlines.  This internal
        # guard is only a last-resort ceiling and must not defeat a renewed
        # progress lease for a healthy slow stream.
        max_request_seconds=spec.maximum_acquisition_seconds,
        resolver=resolver,
        progress_callback=progress_callback,
    )
    original_domain = registrable_domain(candidate.url)
    interaction_rule = next(
        (
            rule
            for rule in spec.interactive_browser_rules
            if (
                original_domain == rule.domain
                or original_domain.endswith(f".{rule.domain}")
            )
            and re.search(rule.url_pattern, candidate.url)
        ),
        None,
    )
    browser = (
        SafeBrowserFetcher(
            allowed_domains=allowed_domains,
            robots_fetcher=static,
            browser_channel=browser_channel,
            resolver=resolver,
            interaction_steps=(
                tuple(step.model_dump(mode="json") for step in interaction_rule.steps)
                if interaction_rule
                else ()
            ),
            storage_state_path=(interaction_rule.storage_state_path if interaction_rule else None),
        )
        if spec.use_browser_fallback
        else None
    )
    attempts: list[AcquisitionAttempt] = []
    selected_page: Any = None
    selected_mode: str | None = None
    fallback_reason: str | None = None
    try:
        try:
            request_headers = (
                {
                    "Referer": "https://star.sse.com.cn/listing/renewal/ipo/",
                    "Accept": "application/json,*/*;q=0.1",
                }
                if host == "query.sse.com.cn"
                else None
            )
            static_page = await static.fetch(target_url, request_headers=request_headers)
        except (FetchFailure, httpx.HTTPError) as static_error:
            if browser is None:
                raise
            fallback_reason = f"static_failed:{getattr(static_error, 'code', type(static_error).__name__)}"
            routed = await ContentFetcherRouter(static, browser).fetch(
                target_url,
                force_browser=getattr(static_error, "code", None) != "robots_denied",
            )
            attempts.extend(routed.attempts)
            selected_page = routed.selected.page
            selected_mode = routed.selected.render_mode.value
        else:
            if (
                static_page.body.startswith(b"%PDF-")
                or static_page.content_type == "application/pdf"
                or static_page.content_type.startswith("image/")
                or _is_structured_content(static_page.content_type, static_page.body)
                or detect_office_kind(static_page.body, static_page.content_type) is not None
            ):
                selected_page = static_page
                selected_mode = "http"
            else:
                assessment = assess_evidence_usability(
                    static_page.body,
                    content_type=static_page.content_type,
                    source_url=static_page.final_url,
                )
                static_attempt = AcquisitionAttempt(
                    render_mode=RenderMode.HTTP,
                    fetcher="safe_http",
                    fetcher_version=httpx.__version__,
                    page=static_page,
                    assessment=assessment,
                )
                attempts.append(static_attempt)
                if interaction_rule is not None and browser is not None:
                    fallback_reason = "configured_interactive_browser_rule"
                    routed = await ContentFetcherRouter(static, browser).fetch(
                        target_url, force_browser=True
                    )
                    attempts.extend(routed.attempts)
                    selected_page = routed.selected.page
                    selected_mode = routed.selected.render_mode.value
                elif assessment.evidence_usable:
                    selected_page = static_page
                    selected_mode = "http"
                elif browser is not None:
                    fallback_reason = assessment.reason
                    routed = await ContentFetcherRouter(static, browser).fetch(
                        target_url, force_browser=True
                    )
                    attempts.extend(routed.attempts)
                    selected_page = routed.selected.page
                    selected_mode = routed.selected.render_mode.value
                else:
                    raise FetchFailure(
                        "evidence_unusable", f"static evidence unusable: {assessment.reason}"
                    )
        assert selected_page is not None
        if not attempts:
            attempts.append(
                AcquisitionAttempt(
                    render_mode=RenderMode.HTTP,
                    fetcher="safe_http",
                    fetcher_version=httpx.__version__,
                    page=selected_page,
                    assessment=assess_evidence_usability(
                        selected_page.body,
                        content_type=selected_page.content_type,
                        source_url=selected_page.final_url,
                    ),
                )
            )

        robots_id, _, _ = store.save_artifact(
            task_id=task_id,
            artifact_kind="robots_txt",
            filename=f"research-{index:03d}-robots.txt",
            data=selected_page.robots.body,
            content_type="text/plain",
            sensitivity=spec.sensitivity,
            source_url=selected_page.robots.robots_url,
        )
        saved_ids: list[UUID] = [robots_id]
        attempt_records: list[dict[str, Any]] = []
        selected_artifact_id: UUID | None = None
        parent_id: UUID | None = None
        for attempt_number, attempt in enumerate(attempts, start=1):
            artifact_kind = (
                "rendered_browser_dom"
                if attempt.render_mode.value == "browser"
                else "raw_http_response"
            )
            artifact_id, object_key, digest = store.save_artifact(
                task_id=task_id,
                artifact_kind=artifact_kind,
                filename=(
                    f"research-{index:03d}-attempt-{attempt_number:02d}."
                    f"{_extension(attempt.page.content_type, attempt.page.body)}"
                ),
                data=attempt.page.body,
                content_type=attempt.page.content_type,
                sensitivity=spec.sensitivity,
                source_url=attempt.page.final_url,
                parent_artifact_id=parent_id,
                access_policy={"audience": "task_members", "raw_visible": True},
            )
            saved_ids.append(artifact_id)
            progress_callback(
                "raw_artifact_saved",
                {
                    "artifact_id": str(artifact_id),
                    "byte_count": len(attempt.page.body),
                    "content_type": attempt.page.content_type,
                },
            )
            if attempt.page is selected_page:
                selected_artifact_id = artifact_id
            screenshot_id = None
            if getattr(attempt.page, "screenshot", None):
                screenshot_id, _, _ = store.save_artifact(
                    task_id=task_id,
                    artifact_kind="browser_screenshot",
                    filename=f"research-{index:03d}-attempt-{attempt_number:02d}.png",
                    data=attempt.page.screenshot,
                    content_type="image/png",
                    sensitivity=spec.sensitivity,
                    source_url=attempt.page.final_url,
                    parent_artifact_id=artifact_id,
                )
                saved_ids.append(screenshot_id)
            attempt_records.append(
                {
                    "artifact_id": str(artifact_id),
                    "object_key": object_key,
                    "sha256": digest,
                    "render_mode": attempt.render_mode.value,
                    "fetcher": attempt.fetcher,
                    "fetcher_version": attempt.fetcher_version,
                    "status_code": attempt.page.status_code,
                    "content_type": attempt.page.content_type,
                    "evidence_usable_at_route": attempt.assessment.evidence_usable,
                    "route_assessment_reason": attempt.assessment.reason,
                    "screenshot_artifact_id": str(screenshot_id) if screenshot_id else None,
                    "fetcher_metadata": getattr(attempt.page, "metadata", {}),
                }
            )
            parent_id = artifact_id
        assert selected_artifact_id is not None

        blocks: list[Any]
        replay_passed = 0
        extraction_summary: dict[str, Any] | None = None
        structured_summary: dict[str, Any] | None = None
        office_summary: dict[str, Any] | None = None
        media_summary: dict[str, Any] = {}
        discovery_only = False
        parse_body = selected_page.body
        parse_content_type = selected_page.content_type
        parse_artifact_id = selected_artifact_id
        if _is_structured_content(selected_page.content_type, selected_page.body):
            try:
                structured = normalize_structured_document(
                    selected_page.body,
                    selected_page.content_type,
                    source_url=selected_page.final_url,
                )
            except (UnicodeError, ValueError, json.JSONDecodeError) as error:
                raise FetchFailure(
                    "structured_parse_failed",
                    f"could not normalize {selected_page.content_type}: {error}",
                ) from error
            normalized_id, _, normalized_digest = store.save_artifact(
                task_id=task_id,
                artifact_kind="normalized_structured_document",
                filename=f"research-{index:03d}-{structured.kind}.md",
                data=structured.markdown,
                content_type="text/markdown",
                sensitivity=spec.sensitivity,
                source_url=selected_page.final_url,
                parent_artifact_id=selected_artifact_id,
                access_policy={"audience": "task_members", "raw_visible": True},
            )
            saved_ids.append(normalized_id)
            parse_body = structured.markdown
            parse_content_type = "text/markdown"
            parse_artifact_id = normalized_id
            discovery_only = structured.discovery_only
            structured_summary = {
                "kind": structured.kind,
                "item_count": structured.item_count,
                "discovery_only": structured.discovery_only,
                "truncated": structured.truncated,
                "normalized_artifact_id": str(normalized_id),
                "normalized_sha256": normalized_digest,
            }
        else:
            office_kind = detect_office_kind(selected_page.body, selected_page.content_type)
            if office_kind:
                office = await asyncio.to_thread(
                    normalize_office_document,
                    selected_page.body,
                    selected_page.content_type,
                    progress_callback=progress_callback,
                    should_cancel=should_cancel,
                )
                normalized_id, _, normalized_digest = store.save_artifact(
                    task_id=task_id,
                    artifact_kind="normalized_office_document",
                    filename=f"research-{index:03d}-{office.kind}.md",
                    data=office.markdown,
                    content_type="text/markdown",
                    sensitivity=spec.sensitivity,
                    source_url=selected_page.final_url,
                    parent_artifact_id=selected_artifact_id,
                    access_policy={"audience": "task_members", "raw_visible": True},
                )
                saved_ids.append(normalized_id)
                progress_callback(
                    "office_normalization_completed",
                    {
                        "artifact_id": str(normalized_id),
                        "kind": office.kind,
                        "item_count": office.item_count,
                        "section_count": office.section_count,
                    },
                )
                parse_body = office.markdown
                parse_content_type = "text/markdown"
                parse_artifact_id = normalized_id
                office_summary = {
                    "kind": office.kind,
                    "item_count": office.item_count,
                    "section_count": office.section_count,
                    "truncated": office.truncated,
                    "normalized_artifact_id": str(normalized_id),
                    "normalized_sha256": normalized_digest,
                    "raw_parent_artifact_id": str(selected_artifact_id),
                }
        if selected_page.body.startswith(b"%PDF-") or selected_page.content_type == "application/pdf":
            extraction = await asyncio.to_thread(
                extract_pdf_blocks,
                selected_page.body,
                source_id=selected_page.final_url,
                artifact_id=selected_artifact_id,
                enable_ocr=spec.enable_pdf_ocr,
                progress_callback=progress_callback,
                should_cancel=should_cancel,
            )
            blocks = list(extraction.blocks)
            replay_sample = select_pdf_locator_replay_sample(blocks, maximum=64)
            progress_callback(
                "pdf_locator_replay_started",
                {
                    "block_count": len(blocks),
                    "sample_count": len(replay_sample),
                    "mode": (
                        "full" if len(replay_sample) == len(blocks)
                        else "deterministic_document_wide_sample"
                    ),
                },
            )
            replay = await asyncio.to_thread(
                replay_pdf_locators,
                selected_page.body,
                [block.locator for block in replay_sample],
                progress_callback=progress_callback,
                should_cancel=should_cancel,
            )
            replay_passed = sum(item.matched for item in replay)
            progress_callback(
                "pdf_locator_replay_completed",
                {
                    "block_count": len(blocks),
                    "sample_count": len(replay_sample),
                    "replay_passed": replay_passed,
                    "accepted": bool(replay_sample) and replay_passed == len(replay_sample),
                },
            )
            extraction_summary = {
                "page_count": extraction.page_count,
                "native_page_count": extraction.native_page_count,
                "ocr_page_count": extraction.ocr_page_count,
                "unusable_page_count": extraction.unusable_page_count,
                "warnings": list(extraction.warnings),
                "pages": [asdict(page) for page in extraction.pages],
                "locator_population_count": len(blocks),
                "locator_replay_sample_count": len(replay_sample),
                "locator_replay_sample_passed": replay_passed,
                "locator_replay_mode": (
                    "full" if len(replay_sample) == len(blocks)
                    else "deterministic_document_wide_sample"
                ),
                "cited_locator_policy": "every_report_citation_is_replayed_against_raw_artifact",
            }
        elif detect_office_kind(selected_page.body, selected_page.content_type) is not None:
            office_extraction = await asyncio.to_thread(
                extract_office_blocks,
                selected_page.body,
                selected_page.content_type,
                source_id=selected_page.final_url,
                artifact_id=selected_artifact_id,
            )
            blocks = list(office_extraction.blocks)
            replay_passed = sum(
                replay_office_locator(selected_page.body, block.locator).matched
                for block in blocks
            )
            office_summary = {
                **(office_summary or {}),
                "raw_locator_kind": "office_xml_item",
                "part_count": office_extraction.part_count,
                "raw_item_count": office_extraction.item_count,
                "raw_locator_replay_passed": replay_passed,
                "raw_parent_artifact_id": str(selected_artifact_id),
            }
            parse_artifact_id = selected_artifact_id
        elif selected_page.content_type.startswith("image/"):
            media_summary = _image_metadata(selected_page.body, selected_page.content_type)
            try:
                image_extraction = await asyncio.to_thread(
                    extract_image_blocks,
                    selected_page.body,
                    source_id=selected_page.final_url,
                    artifact_id=selected_artifact_id,
                )
            except ImageExtractionError as error:
                if error.code != "image_ocr_dependency_unavailable":
                    raise
                fingerprint = await asyncio.to_thread(image_fingerprint, selected_page.body)
                blocks = []
                replay_passed = 0
                discovery_only = True
                media_summary.update(
                    {
                        "sha256": fingerprint.sha256,
                        "dhash": fingerprint.dhash,
                        "image_format": fingerprint.image_format,
                        "ocr_status": "dependency_unavailable",
                        "ocr_error_code": error.code,
                    }
                )
            else:
                blocks = list(image_extraction.blocks)
                replay = await asyncio.to_thread(
                    replay_image_locators,
                    selected_page.body,
                    [block.locator for block in blocks],
                )
                replay_passed = sum(item.matched for item in replay)
                discovery_only = not blocks
                media_summary.update(
                    {
                        "sha256": image_extraction.fingerprint.sha256,
                        "dhash": image_extraction.fingerprint.dhash,
                        "image_format": image_extraction.fingerprint.image_format,
                        "ocr_status": "succeeded" if blocks else "no_text",
                        "ocr_engine": image_extraction.ocr_engine,
                        "ocr_engine_version": image_extraction.ocr_engine_version,
                        "ocr_language": image_extraction.ocr_language,
                        "ocr_block_count": len(blocks),
                        "warnings": list(image_extraction.warnings),
                    }
                )
            vision_key = os.environ.get("GOOGLE_CLOUD_VISION_API_KEY")
            if vision_key:
                try:
                    vision = await GoogleCloudVisionClient(client, vision_key).analyze(selected_page.body)
                except (ImageExtractionError, httpx.HTTPError) as error:
                    media_summary["vision"] = {
                        "status": "failed",
                        "error_code": getattr(error, "code", type(error).__name__),
                    }
                else:
                    media_summary["vision"] = {
                        "status": "succeeded",
                        "labels": list(vision.labels),
                        "logos": list(vision.logos),
                        "web_entities": list(vision.web_entities),
                        "best_guess_labels": list(vision.best_guess_labels),
                        "web_matches": [asdict(match) for match in vision.web_matches],
                    }
            else:
                media_summary["vision"] = {
                    "status": "not_configured",
                    "required_environment_variable": "GOOGLE_CLOUD_VISION_API_KEY",
                }
        elif "html" in parse_content_type:
            blocks = parse_html_blocks(
                parse_body,
                source_id=selected_page.final_url,
                artifact_id=parse_artifact_id,
            )
            replay_passed = sum(
                replay_html_locator(parse_body, block.locator).matched for block in blocks
            )
        elif parse_content_type.startswith("text/"):
            blocks = parse_text_blocks(
                parse_body,
                source_id=selected_page.final_url,
                artifact_id=parse_artifact_id,
            )
            replay_passed = sum(
                replay_text_locator(parse_body, block.locator).matched for block in blocks
            )
        else:
            raise FetchFailure(
                "connector_unavailable",
                f"no full-text connector for {selected_page.content_type}",
            )
        block_values = [block.model_dump(mode="json") for block in blocks]
        block_texts = [] if discovery_only else [block.normalized_text for block in blocks]
        temporal = derive_temporal_requirement(spec.question, spec.temporal_target_terms)
        combined_block_text = "".join("".join(block_texts).split()).casefold()
        temporal_hits = [
            term
            for term in temporal.target_terms
            if "".join(term.split()).casefold() in combined_block_text
        ]
        publication = extract_publication_metadata(
            selected_page.body, selected_page.content_type
        )
        canonical_url: str | None = None
        navigation_leads: list[NavigationLead] = []
        if (
            candidate.navigation_hop < spec.maximum_navigation_hops
            and (
                "html" in parse_content_type
                or parse_content_type.startswith("text/")
            )
        ):
            canonical_url, navigation_leads = rank_navigation_links(
                body=parse_body,
                content_type=parse_content_type,
                base_url=selected_page.final_url,
                hop=candidate.navigation_hop + 1,
                query_ids=candidate.query_ids,
                dimension_ids=candidate.dimension_ids,
                intents=candidate.intents,
                topic_keywords=candidate.topic_keywords,
                subject_domains=spec.subject_domains,
                document_identity_terms=spec.required_document_identity_terms,
                temporal_requirement=temporal,
                minimum_priority=spec.minimum_navigation_priority,
                limit=spec.maximum_navigation_leads_per_page,
            )
            _apply_document_navigation_policy(spec.question, navigation_leads)
        if candidate.navigation_hop < spec.maximum_navigation_hops:
            known_lead_urls = {lead.url for lead in navigation_leads}
            for followup in github_followup_routes(candidate.url):
                if followup.url in known_lead_urls:
                    continue
                navigation_leads.append(
                    NavigationLead(
                        url=followup.url,
                        from_url=candidate.url,
                        hop=candidate.navigation_hop + 1,
                        anchor_text=followup.kind,
                        relation="github_vertical",
                        resource_type="structured",
                        recommended_route="github_public_api",
                        priority=86.0,
                        reasons=["deterministic_github_web_to_api_route", followup.kind],
                        dimension_ids=sorted(candidate.dimension_ids),
                        query_ids=sorted(candidate.query_ids),
                        intents=sorted(candidate.intents, key=lambda item: item.value),
                        topic_keywords=sorted(candidate.topic_keywords),
                    )
                )
                known_lead_urls.add(followup.url)
            for asset in candidate.image_assets:
                try:
                    asset_url = normalize_url(str(asset["url"]))
                except (KeyError, TypeError, ValueError):
                    continue
                if asset_url in known_lead_urls:
                    continue
                navigation_leads.append(
                    NavigationLead(
                        url=asset_url,
                        from_url=selected_page.final_url,
                        hop=candidate.navigation_hop + 1,
                        anchor_text=candidate.title,
                        relation="image_asset",
                        resource_type="image",
                        recommended_route="safe_image_download_then_ocr_or_vision",
                        priority=82.0,
                        reasons=["brave_image_vertical_original_asset"],
                        dimension_ids=sorted(candidate.dimension_ids),
                        query_ids=sorted(candidate.query_ids),
                        intents=sorted(candidate.intents, key=lambda item: item.value),
                        topic_keywords=sorted(candidate.topic_keywords),
                    )
                )
                known_lead_urls.add(asset_url)
            vision_payload = media_summary.get("vision", {})
            for match in vision_payload.get("web_matches", []) if isinstance(vision_payload, dict) else []:
                try:
                    match_url = normalize_url(str(match["url"]))
                except (KeyError, TypeError, ValueError):
                    continue
                if match_url in known_lead_urls:
                    continue
                navigation_leads.append(
                    NavigationLead(
                        url=match_url,
                        from_url=selected_page.final_url,
                        hop=candidate.navigation_hop + 1,
                        anchor_text=str(match.get("match_type", "reverse image match")),
                        relation="reverse_image_match",
                        resource_type="web",
                        recommended_route="safe_http_then_browser",
                        priority=84.0 if match.get("match_type") in {"page", "full"} else 72.0,
                        reasons=["google_cloud_vision_web_detection", str(match.get("match_type", "unknown"))],
                        dimension_ids=sorted(candidate.dimension_ids),
                        query_ids=sorted(candidate.query_ids),
                        intents=sorted(candidate.intents, key=lambda item: item.value),
                        topic_keywords=sorted(candidate.topic_keywords),
                    )
                )
                known_lead_urls.add(match_url)
        parsed_artifact_id, _, _ = store.save_json(
            task_id=task_id,
            artifact_kind="parsed_blocks",
            filename=f"research-{index:03d}-blocks.json",
            value=block_values,
            sensitivity=spec.sensitivity,
            source_url=selected_page.final_url,
            parent_artifact_id=parse_artifact_id,
            access_policy={"audience": "task_members", "raw_visible": True},
        )
        saved_ids.append(parsed_artifact_id)
        replay_total = (
            int(extraction_summary["locator_replay_sample_count"])
            if extraction_summary is not None
            else len(blocks)
        )
        replay_accepted = replay_passed > 0 and (
            extraction_summary is None or replay_passed == replay_total
        )
        metadata_id, _, _ = store.save_json(
            task_id=task_id,
            artifact_kind="research_fetch_metadata",
            filename=f"research-{index:03d}-fetch.json",
            value={
                "requested_url": candidate.url,
                "final_url": selected_page.final_url,
                "query_ids": sorted(candidate.query_ids),
                "dimension_ids": sorted(candidate.dimension_ids),
                "intents": sorted(item.value for item in candidate.intents),
                "provider_origins": sorted(candidate.providers),
                "connector_route": (
                    {"kind": connector_route.kind, "url": connector_route.url}
                    if connector_route
                    else None
                ),
                "interactive_browser_rule": (
                    {
                        "domain": interaction_rule.domain,
                        "url_pattern": interaction_rule.url_pattern,
                        "step_count": len(interaction_rule.steps),
                        "storage_state_configured": bool(interaction_rule.storage_state_path),
                    }
                    if interaction_rule
                    else None
                ),
                "robots_artifact_id": str(robots_id),
                "robots_decision": selected_page.robots.decision,
                "selected_raw_artifact_id": str(selected_artifact_id),
                "parsed_blocks_artifact_id": str(parsed_artifact_id),
                "block_count": len(blocks),
                "locator_replay_passed": replay_passed,
                "locator_replay_total": replay_total,
                "locator_population_total": len(blocks),
                "fallback_reason": fallback_reason,
                "attempts": attempt_records,
                "pdf_extraction": extraction_summary,
                "structured_extraction": structured_summary,
                "office_extraction": office_summary,
                "media_extraction": media_summary or None,
                "canonical_url": canonical_url,
                "publication_metadata": publication,
                "navigation_hop": candidate.navigation_hop,
                "discovered_from_urls": sorted(candidate.discovered_from_urls),
                "navigation_relations": sorted(candidate.navigation_relations),
                "discovery_methods": sorted(candidate.discovery_methods),
                "navigation_leads": [lead.model_dump(mode="json") for lead in navigation_leads],
                "request_trace": static.request_trace,
            },
            sensitivity=spec.sensitivity,
            source_url=selected_page.final_url,
            parent_artifact_id=selected_artifact_id,
        )
        saved_ids.append(metadata_id)
        source = EvidenceSource(
            requested_url=candidate.url,
            final_url=selected_page.final_url,
            registrable_domain=registrable_domain(selected_page.final_url),
            query_ids=sorted(candidate.query_ids),
            dimension_ids=sorted(candidate.dimension_ids),
            intents=sorted(candidate.intents, key=lambda item: item.value),
            status=(
                "discovery_only"
                if discovery_only
                else "fetched" if replay_accepted else "failed"
            ),
            content_type=selected_page.content_type,
            render_mode=selected_mode,
            raw_artifact_id=selected_artifact_id,
            parsed_blocks_artifact_id=parsed_artifact_id,
            replayable_block_count=0 if discovery_only else replay_passed,
            error_code=None if discovery_only or replay_accepted else "locator_replay_failed",
            navigation_hop=candidate.navigation_hop,
            discovered_from_urls=sorted(candidate.discovered_from_urls),
            navigation_relations=sorted(candidate.navigation_relations),
            discovery_methods=sorted(candidate.discovery_methods),
            canonical_url=canonical_url,
            published_at=publication["published_at"],
            updated_at=publication["updated_at"],
            temporal_target_hits=temporal_hits,
            media_metadata=media_summary,
        )
        return source, block_texts, saved_ids, navigation_leads
    except (
        FetchFailure,
        AcquisitionFailure,
        PDFExtractionError,
        ImageExtractionError,
        OfficeExtractionError,
        httpx.HTTPError,
    ) as error:
        code = getattr(error, "code", type(error).__name__)
        status = "blocked" if code in {"robots_denied", "domain_not_allowed", "url_security"} else (
            "unsupported" if code == "connector_unavailable" else "failed"
        )
        return (
            EvidenceSource(
                requested_url=candidate.url,
                registrable_domain=domain,
                query_ids=sorted(candidate.query_ids),
                dimension_ids=sorted(candidate.dimension_ids),
                intents=sorted(candidate.intents, key=lambda item: item.value),
                status=status,
                error_code=code,
                error=str(error)[:1000],
                navigation_hop=candidate.navigation_hop,
                discovered_from_urls=sorted(candidate.discovered_from_urls),
                navigation_relations=sorted(candidate.navigation_relations),
                discovery_methods=sorted(candidate.discovery_methods),
            ),
            [],
            [],
            [],
        )


async def _run_with_resources(
    spec: ResearchRunSpec,
    *,
    store: TaskStore,
    task_id: UUID,
    discovery_client: httpx.AsyncClient,
    acquisition_client: httpx.AsyncClient,
    resolver: ResilientHostResolver,
    connection_trace: list[dict[str, Any]],
    browser_channel: str | None,
) -> ResearchRunReport:
    actions: list[ResearchAction] = []
    plan_action = _new_action(actions, ActionType.PLAN, round_number=0)
    provider = DeepSeekProvider(
        api_key=os.environ["DEEPSEEK_API_KEY"],
        base_url=os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
        model=spec.model,
    )
    try:
        plan, plan_artifact_id = await asyncio.to_thread(
            plan_research,
            spec,
            task_id=task_id,
            store=store,
            provider=provider,
        )
    except Exception as error:
        _finish_action(
            plan_action,
            ActionStatus.FAILED,
            error_code=getattr(error, "code", type(error).__name__),
        )
        raise
    _finish_action(
        plan_action,
        ActionStatus.SUCCEEDED,
        output_artifact_ids=[plan_artifact_id],
        detail={"dimension_count": len(plan.dimensions), "query_count": len(plan.queries)},
    )

    query_attempts, pool, candidates_by_dimension, configured, unavailable = await _discover(
        spec=spec,
        plan=plan,
        plan_artifact_id=plan_artifact_id,
        store=store,
        task_id=task_id,
        client=discovery_client,
        actions=actions,
    )
    unavailable = sorted(
        set(unavailable)
        | set(_runtime_unavailable_providers(configured, query_attempts))
    )
    provider_health = _provider_runtime_health(configured, query_attempts)
    provider_health_id, _, _ = store.save_json(
        task_id=task_id,
        artifact_kind="research_provider_health",
        filename="research-provider-health.json",
        value=[item.model_dump(mode="json") for item in provider_health],
        sensitivity=spec.sensitivity,
        parent_artifact_id=plan_artifact_id,
    )
    degraded_providers = [
        item.provider for item in provider_health if item.state != "healthy"
    ]
    store.append_event(
        task_id,
        "research.providers.assessed",
        "research-controller",
        {
            "artifact_id": str(provider_health_id),
            "degraded_or_unavailable": degraded_providers,
            "health": [item.model_dump(mode="json") for item in provider_health],
        },
    )
    _inject_subject_seeds(
        spec=spec,
        plan=plan,
        pool=pool,
        candidate_urls_by_dimension=candidates_by_dimension,
    )
    _inject_market_data_seeds(
        spec=spec,
        plan=plan,
        pool=pool,
        candidate_urls_by_dimension=candidates_by_dimension,
    )
    _inject_official_filing_seeds(
        spec=spec,
        plan=plan,
        pool=pool,
        candidate_urls_by_dimension=candidates_by_dimension,
    )
    evidence_sources: list[EvidenceSource] = []
    block_texts_by_url: dict[str, list[str]] = {}
    visited: set[str] = set()
    selected_pairs: set[tuple[str, QueryIntent]] = set()
    selected_domains: set[str] = set()
    dimension_fetch_counts: dict[str, int] = {
        dimension.id: 0 for dimension in plan.dimensions
    }
    dimension_keywords = {
        dimension.id: dimension.keywords for dimension in plan.dimensions
    }
    coverage: list[DimensionCoverage] = []
    stop_decision: StopDecision | None = None
    navigation_leads: list[NavigationLead] = []
    temporal_audit = TemporalAudit()
    document_identity_audit = DocumentIdentityAudit()
    dynamic_stop_audit: DynamicStopAudit | None = None
    round_progress: list[ResearchRoundProgress] = []
    per_round = max(1, math.ceil(spec.maximum_fetches / spec.maximum_rounds))
    fetch_index = 0
    loop = asyncio.get_running_loop()
    acquisition_deadline = loop.time() + spec.maximum_acquisition_seconds
    acquisition_time_exhausted = False
    run_temporal_requirement = derive_temporal_requirement(
        spec.question, spec.temporal_target_terms
    )
    temporal_target_observed = False

    for round_number in range(1, spec.maximum_rounds + 1):
        round_start_domains = set(selected_domains)
        round_start_pairs = set(selected_pairs)
        round_start_high_value_leads = {
            lead.url
            for lead in navigation_leads
            if _navigation_lead_is_obligation(
                lead,
                temporal_audit=temporal_audit,
                document_identity_audit=document_identity_audit,
            )
        }
        round_budget = min(per_round, spec.maximum_fetches - len(visited))
        newly_replayable = 0
        round_fetches = 0
        while round_fetches < round_budget:
            remaining_seconds = acquisition_deadline - loop.time()
            if remaining_seconds <= 0:
                acquisition_time_exhausted = True
                break
            selected = _select_candidates(
                pool,
                visited=visited,
                selected_pairs=selected_pairs,
                selected_domains=selected_domains,
                dimension_keywords=dimension_keywords,
                limit=1,
                dimension_fetch_counts=dimension_fetch_counts,
                preferred_domains=set(spec.subject_domains)
                | {
                    domain
                    for dimension in plan.dimensions
                    for query in dimension.queries
                    for domain in query.include_domains
                },
                temporal_target_already_observed=temporal_target_observed,
            )
            if not selected:
                break
            candidate = selected[0]
            visited.add(candidate.url)
            for dimension_id in candidate.dimension_ids:
                dimension_fetch_counts[dimension_id] = (
                    dimension_fetch_counts.get(dimension_id, 0) + 1
                )
            round_fetches += 1
            fetch_index += 1
            for lead in navigation_leads:
                if lead.url == candidate.url:
                    lead.selected_for_fetch = True
            action = _new_action(
                actions,
                ActionType.FETCH,
                round_number=round_number,
                target_url=candidate.url,
                detail={
                    "query_ids": sorted(candidate.query_ids),
                    "dimension_ids": sorted(candidate.dimension_ids),
                    "intents": sorted(item.value for item in candidate.intents),
                    "navigation_hop": candidate.navigation_hop,
                    "discovered_from_urls": sorted(candidate.discovered_from_urls),
                    "navigation_relations": sorted(candidate.navigation_relations),
                },
            )
            candidate_hard_timeout = min(
                spec.maximum_seconds_per_candidate, remaining_seconds
            )
            candidate_idle_timeout = min(
                spec.maximum_candidate_idle_seconds, candidate_hard_timeout
            )
            progress = _CandidateProgress()
            try:
                source, texts, artifact_ids, discovered_leads = await _await_with_progress_deadlines(
                    _fetch_candidate(
                        candidate,
                        index=fetch_index,
                        spec=spec,
                        store=store,
                        task_id=task_id,
                        client=acquisition_client,
                        resolver=resolver,
                        browser_channel=browser_channel,
                        progress_callback=progress.update,
                        should_cancel=progress.cancel_requested.is_set,
                    ),
                    progress=progress,
                    idle_seconds=candidate_idle_timeout,
                    hard_seconds=candidate_hard_timeout,
                    maximum_progress_extensions=spec.maximum_candidate_progress_extensions,
                    absolute_hard_seconds=remaining_seconds,
                )
            except _CandidateDeadlineExceeded as error:
                artifact_ids = []
                for saved_id in error.progress.saved_artifact_ids:
                    try:
                        artifact_ids.append(UUID(saved_id))
                    except ValueError:
                        continue
                preserved_raw_artifact_id = artifact_ids[0] if artifact_ids else None
                partial_artifact_id: UUID | None = None
                if error.progress.partial_body:
                    partial_artifact_id, _, _ = store.save_artifact(
                        task_id=task_id,
                        artifact_kind="partial_download_checkpoint",
                        filename=f"research-{fetch_index:03d}.part",
                        data=error.progress.partial_body,
                        content_type="application/octet-stream",
                        sensitivity=spec.sensitivity,
                        source_url=candidate.url,
                        access_policy={"audience": "task_members", "raw_visible": True},
                    )
                    artifact_ids.append(partial_artifact_id)
                checkpoint_id, _, _ = store.save_json(
                    task_id=task_id,
                    artifact_kind="candidate_progress_checkpoint",
                    filename=f"research-{fetch_index:03d}-progress.json",
                    value={
                        "url": candidate.url,
                        "error_code": error.code,
                        "error": str(error),
                        "idle_timeout_seconds": candidate_idle_timeout,
                        "hard_timeout_seconds": candidate_hard_timeout,
                        "maximum_progress_extensions": spec.maximum_candidate_progress_extensions,
                        "partial_artifact_id": (
                            str(partial_artifact_id) if partial_artifact_id else None
                        ),
                        "resume_policy": (
                            "checkpoint_eligible_for_future_range_resume_after_validator_check"
                            if str(error.progress.partial_metadata.get("accept_ranges", "")).casefold()
                            == "bytes"
                            else "automatic_resume_unavailable_partial_bytes_retained_for_audit"
                        ),
                        "progress": error.progress.snapshot(),
                    },
                    sensitivity=spec.sensitivity,
                    parent_artifact_id=(
                        partial_artifact_id
                        or (artifact_ids[-1] if artifact_ids else plan_artifact_id)
                    ),
                )
                artifact_ids.append(checkpoint_id)
                source = EvidenceSource(
                    requested_url=candidate.url,
                    registrable_domain=registrable_domain(candidate.url),
                    query_ids=sorted(candidate.query_ids),
                    dimension_ids=sorted(candidate.dimension_ids),
                    intents=sorted(candidate.intents, key=lambda item: item.value),
                    status="failed",
                    raw_artifact_id=preserved_raw_artifact_id,
                    error_code=error.code,
                    error=str(error),
                    navigation_hop=candidate.navigation_hop,
                    discovered_from_urls=sorted(candidate.discovered_from_urls),
                    navigation_relations=sorted(candidate.navigation_relations),
                    discovery_methods=sorted(candidate.discovery_methods),
                )
                texts, discovered_leads = [], []
            source.document_year = candidate.document_year
            source.document_identity_label = candidate.title or None
            evidence_sources.append(source)
            block_texts_by_url[candidate.url] = texts
            if texts:
                _inject_official_filing_seeds(
                    spec=spec,
                    plan=plan,
                    pool=pool,
                    candidate_urls_by_dimension=candidates_by_dimension,
                    observed_texts=texts,
                )
            if any(
                text_matches_target(text, run_temporal_requirement)
                for text in texts
            ):
                temporal_target_observed = True
            for lead in navigation_leads:
                if lead.url == candidate.url:
                    lead.fetch_status = source.status
            if source.status == "fetched" and source.replayable_block_count:
                newly_replayable += 1
                selected_domains.add(source.registrable_domain)
                selected_pairs.update(
                    (dimension_id, intent)
                    for dimension_id in source.dimension_ids
                    for intent in source.intents
                )
                _finish_action(
                    action,
                    ActionStatus.SUCCEEDED,
                    output_artifact_ids=artifact_ids,
                    detail={
                        "final_url": source.final_url,
                        "replayable_block_count": source.replayable_block_count,
                        "render_mode": source.render_mode,
                        "navigation_lead_count": len(discovered_leads),
                    },
                )
            elif source.status == "discovery_only":
                _finish_action(
                    action,
                    ActionStatus.SUCCEEDED,
                    output_artifact_ids=artifact_ids,
                    detail={
                        "source_status": source.status,
                        "navigation_lead_count": len(discovered_leads),
                        "evidence_admitted": False,
                    },
                )
            else:
                action_status = ActionStatus.BLOCKED if source.status == "blocked" else ActionStatus.FAILED
                _finish_action(
                    action,
                    action_status,
                    output_artifact_ids=artifact_ids,
                    error_code=source.error_code,
                    detail={"source_status": source.status},
                )
            store.append_event(
                task_id,
                "research.fetch.completed",
                "research-controller",
                {
                    "url": candidate.url,
                    "status": source.status,
                    "error_code": source.error_code,
                    "replayable_block_count": source.replayable_block_count,
                    "navigation_hop": candidate.navigation_hop,
                    "progress": progress.snapshot(),
                },
            )
            if loop.time() >= acquisition_deadline:
                acquisition_time_exhausted = True
            if discovered_leads:
                navigation_leads.extend(discovered_leads)
                expand_action = _new_action(
                    actions,
                    ActionType.EXPAND_NAVIGATION,
                    round_number=round_number,
                    target_url=source.final_url or candidate.url,
                    input_artifact_ids=artifact_ids,
                    detail={"lead_count": len(discovered_leads)},
                )
                added_count = _merge_navigation_leads(
                    pool=pool,
                    leads=discovered_leads,
                    candidate_urls_by_dimension=candidates_by_dimension,
                    maximum_candidates=spec.maximum_navigation_candidates,
                )
                frontier_id, _, _ = store.save_json(
                    task_id=task_id,
                    artifact_kind="research_navigation_frontier",
                    filename=f"research-navigation-{fetch_index:03d}.json",
                    value={
                        "source_url": source.final_url or candidate.url,
                        "source_hop": candidate.navigation_hop,
                        "added_candidate_count": added_count,
                        "leads": [lead.model_dump(mode="json") for lead in discovered_leads],
                        "policy": {
                            "link_text_is_evidence": False,
                            "leads_require_guarded_fetch": True,
                            "maximum_hops": spec.maximum_navigation_hops,
                        },
                    },
                    sensitivity=spec.sensitivity,
                    parent_artifact_id=artifact_ids[-1] if artifact_ids else plan_artifact_id,
                )
                _finish_action(
                    expand_action,
                    ActionStatus.SUCCEEDED,
                    output_artifact_ids=[frontier_id],
                    detail={"added_candidate_count": added_count},
                )

        assess_action = _new_action(
            actions,
            ActionType.ASSESS_GAPS,
            round_number=round_number,
        )
        temporal_audit = _build_temporal_audit(
            spec=spec,
            plan=plan,
            query_attempts=query_attempts,
            evidence_sources=evidence_sources,
            block_texts_by_url=block_texts_by_url,
        )
        document_identity_audit = build_document_identity_audit(
            spec=spec,
            evidence_sources=evidence_sources,
            block_texts_by_url=block_texts_by_url,
            navigation_leads=navigation_leads,
        )
        obligation_urls = {
            lead.url
            for lead in navigation_leads
            if _navigation_lead_is_obligation(
                lead,
                temporal_audit=temporal_audit,
                document_identity_audit=document_identity_audit,
            )
        }
        pending_navigation_by_dimension: dict[str, int] = {}
        for dimension in plan.dimensions:
            pending_urls = {
                lead.url
                for lead in navigation_leads
                if dimension.id in lead.dimension_ids
                and lead.url in obligation_urls
                and lead.url not in visited
                and lead.url in pool
            }
            if pending_urls:
                pending_navigation_by_dimension[dimension.id] = len(pending_urls)
        coverage = assess_coverage(
            spec=spec,
            plan=plan,
            query_attempts=query_attempts,
            evidence_sources=evidence_sources,
            candidate_urls_by_dimension=candidates_by_dimension,
            block_texts_by_url=block_texts_by_url,
            temporal_audit=temporal_audit,
            document_identity_audit=document_identity_audit,
            pending_navigation_by_dimension=pending_navigation_by_dimension,
        )
        coverage_id, _, _ = store.save_json(
            task_id=task_id,
            artifact_kind="research_coverage",
            filename=f"research-coverage-round-{round_number}.json",
            value=[item.model_dump(mode="json") for item in coverage],
            sensitivity=spec.sensitivity,
            parent_artifact_id=plan_artifact_id,
        )
        remaining = sum(url not in visited for url in pool)
        current_high_value_leads = {
            lead.url
            for lead in navigation_leads
            if lead.url in obligation_urls
        }
        round_progress.append(
            ResearchRoundProgress(
                round_number=round_number,
                newly_replayable_sources=newly_replayable,
                new_distinct_domains=len(selected_domains - round_start_domains),
                new_dimension_intent_pairs=len(selected_pairs - round_start_pairs),
                new_high_value_navigation_leads=len(
                    current_high_value_leads - round_start_high_value_leads
                ),
                remaining_candidate_count=remaining,
            )
        )
        dynamic_stop_audit = build_dynamic_stop_audit(
            round_number=round_number,
            spec=spec,
            plan=plan,
            coverage=coverage,
            evidence_sources=evidence_sources,
            temporal_audit=temporal_audit,
            document_identity_audit=document_identity_audit,
            pending_high_value_navigation_count=sum(
                pending_navigation_by_dimension.values()
            ),
            remaining_candidate_count=remaining,
            round_progress=round_progress,
            previous_audit=dynamic_stop_audit,
        )
        dynamic_stop_id, _, _ = store.save_json(
            task_id=task_id,
            artifact_kind="research_dynamic_stop_audit",
            filename=f"research-dynamic-stop-round-{round_number}.json",
            value=dynamic_stop_audit.model_dump(mode="json"),
            sensitivity=spec.sensitivity,
            parent_artifact_id=coverage_id,
        )
        stop_decision = decide_stop(
            round_number=round_number,
            spec=spec,
            coverage=coverage,
            query_attempts=query_attempts,
            newly_replayable_sources=newly_replayable,
            remaining_candidate_count=remaining,
            total_replayable_source_count=sum(
                source.status == "fetched" and source.replayable_block_count > 0
                for source in evidence_sources
            ),
            acquisition_time_exhausted=acquisition_time_exhausted,
            closure_audit=dynamic_stop_audit,
        )
        stop_id, _, _ = store.save_json(
            task_id=task_id,
            artifact_kind="research_stop_decision",
            filename=f"research-stop-round-{round_number}.json",
            value=stop_decision.model_dump(mode="json"),
            sensitivity=spec.sensitivity,
            parent_artifact_id=dynamic_stop_id,
        )
        _finish_action(
            assess_action,
            ActionStatus.SUCCEEDED,
            output_artifact_ids=[coverage_id, dynamic_stop_id, stop_id],
            detail={
                "outcome": stop_decision.outcome.value,
                "blocking_gap_count": len(stop_decision.unresolved_gaps),
                "remaining_candidate_count": remaining,
                "pending_high_value_navigation_count": sum(
                    pending_navigation_by_dimension.values()
                ),
                "temporal_audit": temporal_audit.model_dump(mode="json"),
                "document_identity_audit": document_identity_audit.model_dump(mode="json"),
                "dynamic_stop_audit": dynamic_stop_audit.model_dump(mode="json"),
            },
        )
        if stop_decision.outcome != StopOutcome.CONTINUE:
            break

    assert stop_decision is not None
    stop_action = _new_action(actions, ActionType.STOP, round_number=stop_decision.round_number)
    _finish_action(
        stop_action,
        ActionStatus.SUCCEEDED,
        detail={"outcome": stop_decision.outcome.value, "reasons": stop_decision.reasons},
    )
    network_id, _, _ = store.save_json(
        task_id=task_id,
        artifact_kind="research_network_trace",
        filename="research-network-trace.json",
        value={
            "resolver_events": resolver.events,
            "connection_attempts": connection_trace,
        },
        sensitivity=spec.sensitivity,
        parent_artifact_id=plan_artifact_id,
    )
    report_closure = None
    if spec.enable_report_closure:
        closure_action = _new_action(
            actions,
            ActionType.BUILD_EVIDENCE_PACKET,
            round_number=stop_decision.round_number,
            input_artifact_ids=[plan_artifact_id],
            detail={"stage": "source_quality_to_final_report_closure"},
        )
        try:
            report_closure = await asyncio.to_thread(
                run_report_closure,
                spec=spec,
                plan=plan,
                evidence_sources=evidence_sources,
                coverage=coverage,
                stop_decision=stop_decision,
                store=store,
                task_id=task_id,
                provider=provider,
                parent_artifact_id=plan_artifact_id,
            )
        except Exception as error:
            _finish_action(
                closure_action,
                ActionStatus.FAILED,
                error_code=getattr(error, "code", type(error).__name__),
                detail={"error": str(error)[:1000]},
            )
            store.append_event(
                task_id,
                "research.report.failed",
                "research-controller",
                {
                    "error_code": getattr(error, "code", type(error).__name__),
                    "error": str(error)[:1000],
                },
            )
            raise
        _finish_action(
            closure_action,
            ActionStatus.SUCCEEDED,
            output_artifact_ids=[
                report_closure.source_quality_artifact_id,
                report_closure.evidence_packet_artifact_id,
                report_closure.claim_audit_artifact_id,
                report_closure.final_report_json_artifact_id,
                report_closure.final_report_markdown_artifact_id,
                report_closure.closure_artifact_id,
            ],
            detail={
                "status": report_closure.status,
                "accepted_claim_count": report_closure.accepted_claim_count,
                "rejected_claim_count": report_closure.rejected_claim_count,
            },
        )
    report = ResearchRunReport(
        task_id=task_id,
        spec_id=spec.id,
        question=spec.question,
        plan_artifact_id=plan_artifact_id,
        plan=plan,
        configured_providers=configured,
        unavailable_providers=unavailable,
        provider_health=provider_health,
        actions=actions,
        query_attempts=query_attempts,
        evidence_sources=evidence_sources,
        dimension_coverage=coverage,
        stop_decision=stop_decision,
        report_status=report_closure.status if report_closure else "not_requested",
        report_closure_artifact_id=(report_closure.closure_artifact_id if report_closure else None),
        final_report_json_artifact_id=(
            report_closure.final_report_json_artifact_id if report_closure else None
        ),
        final_report_markdown_artifact_id=(
            report_closure.final_report_markdown_artifact_id if report_closure else None
        ),
        accepted_claim_count=(report_closure.accepted_claim_count if report_closure else 0),
        rejected_claim_count=(report_closure.rejected_claim_count if report_closure else 0),
        navigation_leads=navigation_leads,
        temporal_audit=temporal_audit,
        document_identity_audit=document_identity_audit,
        dynamic_stop_audit=dynamic_stop_audit,
        limitations=[
            "Search snippets are stored only as discovery leads and never count as evidence.",
            "Acquisition sufficiency and final-report publication are separate gates; only report_status describes report readiness.",
            "Search-result pages can now expand a bounded multi-hop navigation frontier; links remain leads until guarded fetch, parsing, and replay succeed.",
            "Implemented retrieval routes include GitHub public objects, Reddit and Hacker News public threads, JSON/XML APIs, RSS/Atom, sitemaps, modern DOCX/XLSX/PPTX files, Brave news/image verticals, and owner-authorized bounded browser interactions.",
            "Candidate work uses progress-aware idle deadlines plus a separate hard ceiling; timeout checkpoints retain progress metadata, completed artifacts, and any partial HTTP body available at cancellation.",
            "Remaining retrieval gaps include legacy binary DOC/XLS/PPT extraction, OCR/vision-based semantic admission of image assets, broad authenticated social-platform coverage (including X), and automatic discovery of arbitrary signed-in interaction flows; these remain explicit gaps rather than assumed successes.",
            f"Network resolver trace artifact: {network_id}",
        ],
    )
    report_artifact_id, _, _ = store.save_json(
        task_id=task_id,
        artifact_kind="research_controller_report",
        filename="research-controller-report.json",
        value=report.model_dump(mode="json"),
        sensitivity=spec.sensitivity,
        parent_artifact_id=plan_artifact_id,
    )
    report.report_artifact_id = report_artifact_id
    store.save_json(
        task_id=task_id,
        artifact_kind="research_action_ledger",
        filename="research-action-ledger.json",
        value=[action.model_dump(mode="json") for action in actions],
        sensitivity=spec.sensitivity,
        parent_artifact_id=report_artifact_id,
    )
    store.append_event(
        task_id,
        "research.controller.completed",
        "research-controller",
        {
            "outcome": stop_decision.outcome.value,
            "report_artifact_id": str(report_artifact_id),
            "replayable_source_count": sum(
                source.status == "fetched" for source in evidence_sources
            ),
            "blocking_gap_count": len(stop_decision.unresolved_gaps),
            "report_status": report.report_status,
            "accepted_claim_count": report.accepted_claim_count,
            "rejected_claim_count": report.rejected_claim_count,
        },
    )
    store.set_task_status(task_id, "review")
    return report


async def run_research(
    spec: ResearchRunSpec,
    *,
    browser_channel: str | None = None,
    scope_card: ResearchScopeCard | None = None,
) -> ResearchRunReport:
    load_env_file(Path(".env"))
    timeout = httpx.Timeout(20, connect=10, read=20)
    resolver = ResilientHostResolver()
    connection_trace: list[dict[str, Any]] = []
    with TaskStore() as store:
        task_id = store.create_task(
            title=spec.title,
            task_type="question_driven_research",
            sensitivity=spec.sensitivity,
            created_by=spec.created_by,
            policy={
                "spec_id": spec.id,
                "as_of": spec.as_of.isoformat(),
                "public_sources_only": True,
                "snippet_is_evidence": False,
                "limits": {
                    "rounds": spec.maximum_rounds,
                    "queries": spec.maximum_queries,
                    "fetches": spec.maximum_fetches,
                },
            },
        )
        store.set_task_status(task_id, "running")
        if scope_card is not None:
            store.save_json(
                task_id=task_id,
                artifact_kind="research_scope_card",
                filename="research-scope-card-confirmed.json",
                value=scope_card.model_dump(mode="json"),
                sensitivity=spec.sensitivity,
            )
        store.save_json(
            task_id=task_id,
            artifact_kind="research_run_spec",
            filename="research-run-spec.json",
            value=spec.model_dump(mode="json"),
            sensitivity=spec.sensitivity,
        )
        try:
            async with httpx.AsyncClient(timeout=timeout, trust_env=True) as discovery_client:
                async with create_pinned_async_client(
                    timeout=timeout,
                    resolver=resolver,
                    connection_trace=connection_trace,
                ) as acquisition_client:
                    return await _run_with_resources(
                        spec,
                        store=store,
                        task_id=task_id,
                        discovery_client=discovery_client,
                        acquisition_client=acquisition_client,
                        resolver=resolver,
                        connection_trace=connection_trace,
                        browser_channel=browser_channel,
                    )
        except Exception as error:
            store.set_task_status(task_id, "failed")
            store.append_event(
                task_id,
                "research.controller.failed",
                "research-controller",
                {
                    "error_code": getattr(error, "code", type(error).__name__),
                    "error_type": type(error).__name__,
                },
            )
            raise


class IntakeConfirmationRequired(RuntimeError):
    """The scope card is saved, but a material ambiguity blocks autonomous research."""

    def __init__(self, task_id: UUID, scope_card: ResearchScopeCard) -> None:
        super().__init__("research intake requires confirmation")
        self.task_id = task_id
        self.scope_card = scope_card


async def run_question(
    question: str,
    *,
    as_of: date,
    language: str = "zh-CN",
    sensitivity: str = "public",
    created_by: str = "local-dev",
    owner_authorized: bool = False,
    model: str = "deepseek-v4-pro",
    enabled_search_providers: list[str] | None = None,
    browser_channel: str | None = None,
) -> ResearchRunReport:
    """Resolve a raw question inside the task, then run the existing research loop."""

    load_env_file(Path(".env"))
    timeout = httpx.Timeout(20, connect=10, read=20)
    resolver = ResilientHostResolver()
    connection_trace: list[dict[str, Any]] = []
    with TaskStore() as store:
        task_id = store.create_task(
            title=question[:200],
            task_type="question_driven_research",
            sensitivity=sensitivity,
            created_by=created_by,
            policy={
                "as_of": as_of.isoformat(),
                "public_sources_only": sensitivity == "public",
                "snippet_is_evidence": False,
                "research_intake": "automatic_audited_scope_card",
            },
        )
        store.set_task_status(task_id, "running")
        provider = DeepSeekProvider(
            api_key=os.environ["DEEPSEEK_API_KEY"],
            base_url=os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
            model=model,
        )
        try:
            scope_card, spec, _, _ = await asyncio.to_thread(
                intake_question,
                question,
                as_of=as_of,
                language=language,
                sensitivity=sensitivity,
                created_by=created_by,
                owner_authorized=owner_authorized,
                task_id=task_id,
                store=store,
                provider=provider,
                enabled_search_providers=enabled_search_providers,
            )
        except Exception as error:
            store.set_task_status(task_id, "failed")
            store.append_event(
                task_id,
                "research.intake.controller_failed",
                "research-controller",
                {
                    "error_code": getattr(error, "code", type(error).__name__),
                    "error_type": type(error).__name__,
                },
            )
            raise
        if not scope_card.safe_to_proceed:
            store.set_task_status(task_id, "review")
            store.append_event(
                task_id,
                "research.intake.confirmation_required",
                "research-controller",
                {"reasons": scope_card.confirmation_reasons},
            )
            raise IntakeConfirmationRequired(task_id, scope_card)
        try:
            async with httpx.AsyncClient(timeout=timeout, trust_env=True) as discovery_client:
                async with create_pinned_async_client(
                    timeout=timeout,
                    resolver=resolver,
                    connection_trace=connection_trace,
                ) as acquisition_client:
                    return await _run_with_resources(
                        spec,
                        store=store,
                        task_id=task_id,
                        discovery_client=discovery_client,
                        acquisition_client=acquisition_client,
                        resolver=resolver,
                        connection_trace=connection_trace,
                        browser_channel=browser_channel,
                    )
        except Exception as error:
            store.set_task_status(task_id, "failed")
            store.append_event(
                task_id,
                "research.controller.failed",
                "research-controller",
                {
                    "error_code": getattr(error, "code", type(error).__name__),
                    "error_type": type(error).__name__,
                },
            )
            raise


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run a real question-driven research acquisition loop")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--spec", type=Path)
    source.add_argument("--question")
    source.add_argument("--scope-card", type=Path)
    parser.add_argument("--as-of", type=date.fromisoformat, default=date.today())
    parser.add_argument("--language", default="zh-CN")
    parser.add_argument("--sensitivity", choices=("public", "internal", "confidential", "restricted"), default="public")
    parser.add_argument("--created-by", default="local-dev")
    parser.add_argument("--owner-authorized", action="store_true")
    parser.add_argument("--model", default="deepseek-v4-pro")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--browser-channel")
    return parser


def main() -> int:
    args = _parser().parse_args()
    try:
        if args.spec:
            spec = ResearchRunSpec.model_validate_json(args.spec.read_text(encoding="utf-8"))
            report = asyncio.run(run_research(spec, browser_channel=args.browser_channel))
        elif args.scope_card:
            scope_card = ResearchScopeCard.model_validate_json(
                args.scope_card.read_text(encoding="utf-8")
            )
            confirmed_card, spec = confirm_scope_card(
                scope_card,
                sensitivity=args.sensitivity,
                created_by=args.created_by,
                owner_authorized=args.owner_authorized,
                model=args.model,
            )
            report = asyncio.run(
                run_research(
                    spec,
                    browser_channel=args.browser_channel,
                    scope_card=confirmed_card,
                )
            )
        else:
            report = asyncio.run(
                run_question(
                    args.question,
                    as_of=args.as_of,
                    language=args.language,
                    sensitivity=args.sensitivity,
                    created_by=args.created_by,
                    owner_authorized=args.owner_authorized,
                    model=args.model,
                    browser_channel=args.browser_channel,
                )
            )
    except IntakeConfirmationRequired as error:
        value = {
            "task_id": str(error.task_id),
            "status": "needs_confirmation",
            "scope_card": error.scope_card.model_dump(mode="json"),
        }
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(
                json.dumps(value, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        print(json.dumps(value, ensure_ascii=False))
        return 2
    value = report.model_dump(mode="json")
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "task_id": str(report.task_id),
                "outcome": report.stop_decision.outcome.value,
                "replayable_sources": sum(
                    source.status == "fetched" for source in report.evidence_sources
                ),
                "acquisition_blocking_gaps": len(report.stop_decision.unresolved_gaps),
                "dynamic_blocking_gates": list(
                    report.dynamic_stop_audit.blocking_gate_ids
                    if report.dynamic_stop_audit is not None
                    else []
                ),
                "report_status": report.report_status,
                "report_artifact_id": str(report.report_artifact_id),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
