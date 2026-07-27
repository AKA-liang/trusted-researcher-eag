"""Acquire prioritized counterevidence leads into task-scoped immutable artifacts."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .contracts import CounterevidenceDimension, CounterevidencePlan, EvidenceGap, GapType
from ..acquisition.browser_fetcher import SafeBrowserFetcher
from ..acquisition.html_blocks import parse_html_blocks
from ..acquisition.http_fetcher import FetchFailure, SafeHTTPFetcher
from ..acquisition.network import create_pinned_async_client
from ..acquisition.router import ContentFetcherRouter
from ..acquisition.security import ResilientHostResolver
from ..acquisition.text_blocks import parse_text_blocks
from ..environment import load_env_file
from ..pilot import source_document_family
from ..task_store import TaskStore


def _gap_type(error: Exception) -> GapType:
    if isinstance(error, FetchFailure):
        if error.code in {"robots_denied", "domain_not_allowed", "url_security"}:
            return GapType.INACCESSIBLE
        if error.status_code in {401, 403}:
            return GapType.INACCESSIBLE
    return GapType.ACQUISITION_FAILED


async def _fetch_one(
    *,
    index: int,
    item: dict[str, Any],
    task_id: Any,
    sensitivity: str,
    client: httpx.AsyncClient,
    store: TaskStore,
    browser_channel: str | None,
    resolver: ResilientHostResolver,
) -> dict[str, Any]:
    url = item["url"]
    allowed_domains = {item["registrable_domain"]}
    static_fetcher = SafeHTTPFetcher(client, allowed_domains=allowed_domains, resolver=resolver)
    browser_fetcher = SafeBrowserFetcher(
        allowed_domains=allowed_domains,
        robots_fetcher=static_fetcher,
        browser_channel=browser_channel,
        resolver=resolver,
    )
    fetcher = ContentFetcherRouter(static_fetcher, browser_fetcher)
    try:
        acquisition = await fetcher.fetch(url)
        selected = acquisition.selected
        page = selected.page
        robots_id, _, _ = store.save_artifact(
            task_id=task_id,
            artifact_kind="robots_txt",
            filename=f"f3-robots-{index:02d}-{urlsplit(page.robots.robots_url).hostname}.txt",
            data=page.robots.body,
            content_type="text/plain",
            sensitivity=sensitivity,
            source_url=page.robots.robots_url,
        )
        attempt_records = []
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
            artifact_kind = "rendered_browser_dom" if attempt.render_mode.value == "browser" else "raw_http_response"
            attempt_id, attempt_object_key, _ = store.save_artifact(
                task_id=task_id,
                artifact_kind=artifact_kind,
                filename=f"f3-page-{index:02d}-attempt-{attempt_index:02d}.{extension}",
                data=attempt.page.body,
                content_type=attempt.page.content_type,
                sensitivity=sensitivity,
                source_url=attempt.page.final_url,
                parent_artifact_id=parent_attempt_id,
            )
            if getattr(attempt.page, "screenshot", None):
                store.save_artifact(
                    task_id=task_id,
                    artifact_kind="browser_screenshot",
                    filename=f"f3-page-{index:02d}-attempt-{attempt_index:02d}.png",
                    data=attempt.page.screenshot,
                    content_type="image/png",
                    sensitivity=sensitivity,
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
        blocks = [{**block.model_dump(mode="json"), "source_url": page.final_url} for block in parsed]
        store.save_json(
            task_id=task_id,
            artifact_kind="parsed_blocks",
            filename=f"f3-page-{index:02d}-blocks.json",
            value=blocks,
            sensitivity=sensitivity,
            source_url=page.final_url,
            parent_artifact_id=raw_id,
        )
        metadata = {
            "research_stage": "F3_counterevidence",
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
            "counterevidence_dimensions": item["dimensions"],
            "counterevidence_claim_ids": item["claim_ids"],
            "counterevidence_query_ids": item["query_ids"],
            "priority_score": item["score"],
        }
        store.save_json(
            task_id=task_id,
            artifact_kind="fetch_metadata",
            filename=f"f3-page-{index:02d}-fetch.json",
            value=metadata,
            sensitivity=sensitivity,
            source_url=page.final_url,
            parent_artifact_id=raw_id,
        )
        store.append_event(
            task_id,
            "page.fetched",
            "counterevidence-fetch-runner",
            {
                "url": page.final_url,
                "blocks": len(blocks),
                "render_mode": selected.render_mode.value,
                "dimensions": item["dimensions"],
            },
        )
        return {"status": "success", "url": url, "metadata": metadata}
    except Exception as error:
        error_code = error.code if isinstance(error, FetchFailure) else type(error).__name__
        source_hash = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        gap = EvidenceGap(
            id=f"F3-FETCH-{source_hash}",
            claim_ids=item["claim_ids"],
            dimension=CounterevidenceDimension(item["dimensions"][0]),
            gap_type=_gap_type(error),
            description=f"Counterevidence candidate could not be acquired: {error_code}",
            source_url=url,
            access_status=error_code,
            next_action="Retry only after checking access status or an approved acquisition route.",
        )
        store.upsert_evidence_gap(task_id=task_id, gap=gap)
        return {"status": "failed", "url": url, "error_code": error_code, "dimensions": item["dimensions"]}


async def run_fetch_manifest(
    plan_path: Path,
    manifest_path: Path,
    *,
    output_path: Path | None = None,
    max_pages: int | None = None,
    browser_channel: str | None = None,
) -> dict[str, Any]:
    load_env_file(Path(".env"))
    plan = CounterevidencePlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest["task_id"] != str(plan.task_id):
        raise ValueError("fetch manifest belongs to a different task")
    selected = manifest["selected"][:max_pages] if max_pages else manifest["selected"]
    timeout = httpx.Timeout(25, connect=10)
    results = []
    resolver = ResilientHostResolver()
    connection_trace: list[dict[str, Any]] = []
    with TaskStore() as store:
        async with create_pinned_async_client(
            timeout=timeout,
            resolver=resolver,
            connection_trace=connection_trace,
        ) as client:
            for index, item in enumerate(selected, start=1):
                results.append(
                    await _fetch_one(
                        index=index,
                        item=item,
                        task_id=plan.task_id,
                        sensitivity="public",
                        client=client,
                        store=store,
                        browser_channel=browser_channel,
                        resolver=resolver,
                    )
                )
        result = {
            "schema_version": "0.1.0",
            "task_id": str(plan.task_id),
            "plan_id": plan.id,
            "selected_page_count": len(selected),
            "successful_page_count": sum(item["status"] == "success" for item in results),
            "failed_page_count": sum(item["status"] == "failed" for item in results),
            "successful_block_count": sum(
                item["metadata"]["block_count"] for item in results if item["status"] == "success"
            ),
            "results": results,
            "network_trace": {
                "resolver_events": resolver.events,
                "connection_attempts": connection_trace,
            },
        }
        result["passed"] = result["successful_page_count"] > 0
        artifact_id, _, digest = store.save_json(
            task_id=plan.task_id,
            artifact_kind="counterevidence_fetch_results",
            filename="counterevidence-fetch-results.json",
            value=result,
            sensitivity="public",
        )
        result["artifact_id"] = str(artifact_id)
        result["sha256"] = digest
        store.append_event(
            plan.task_id,
            "counterevidence.fetch_completed",
            "counterevidence-fetch-runner",
            {
                "selected": result["selected_page_count"],
                "successful": result["successful_page_count"],
                "failed": result["failed_page_count"],
                "blocks": result["successful_block_count"],
                "artifact_id": str(artifact_id),
            },
        )
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Acquire prioritized counterevidence pages")
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--max-pages", type=int)
    parser.add_argument("--browser-channel")
    args = parser.parse_args()
    result = asyncio.run(
        run_fetch_manifest(
            args.plan,
            args.manifest,
            output_path=args.output,
            max_pages=args.max_pages,
            browser_channel=args.browser_channel,
        )
    )
    print(
        json.dumps(
            {
                "task_id": result["task_id"],
                "selected": result["selected_page_count"],
                "successful": result["successful_page_count"],
                "failed": result["failed_page_count"],
                "blocks": result["successful_block_count"],
                "passed": result["passed"],
            },
            ensure_ascii=False,
        )
    )
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
