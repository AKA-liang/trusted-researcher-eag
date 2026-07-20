"""Run selected frozen acquisition samples and produce a comparable score."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid5

import httpx
from publicsuffix2 import get_sld

from .browser_fetcher import SafeBrowserFetcher
from .contracts import RenderMode
from .evaluation import (
    AcquisitionSampleOutcome,
    PageSample,
    load_page_sample_manifest,
    score_acquisition_run,
    write_score,
)
from .html_blocks import parse_html_blocks, replay_html_locator
from .http_fetcher import FetchFailure, SafeHTTPFetcher
from .network import create_pinned_async_client
from .router import ContentFetcherRouter
from .security import URLSecurityError, validate_url_syntax
from .text_blocks import parse_text_blocks, replay_text_locator


SAMPLE_NAMESPACE = UUID("d8feaa14-760b-4e94-b258-737f2c197921")


def _allowed_domain(target: str) -> str:
    host = (urlsplit(target).hostname or "").lower().rstrip(".")
    return get_sld(host) or host


def _parse_and_replay(
    sample: PageSample, body: bytes, source_url: str, content_type: str = "text/html"
) -> tuple[int, int, int]:
    artifact_id = uuid5(SAMPLE_NAMESPACE, f"{sample.id}:{source_url}")
    if "html" in content_type:
        blocks = parse_html_blocks(body, source_id=source_url, artifact_id=artifact_id)
        replayed = sum(replay_html_locator(body, block.locator).matched for block in blocks)
    elif content_type.startswith("text/"):
        blocks = parse_text_blocks(body, source_id=source_url, artifact_id=artifact_id)
        replayed = sum(replay_text_locator(body, block.locator).matched for block in blocks)
    else:
        return 0, 0, 0
    return len(blocks), len(blocks), replayed


async def _run_web_sample(
    sample: PageSample,
    client: httpx.AsyncClient,
    *,
    browser_channel: str | None,
    force_browser: bool,
) -> tuple[AcquisitionSampleOutcome, dict[str, Any]]:
    allowed_domains = {_allowed_domain(sample.target)}
    static = SafeHTTPFetcher(client, allowed_domains=allowed_domains)
    browser = SafeBrowserFetcher(
        allowed_domains=allowed_domains,
        robots_fetcher=static,
        browser_channel=browser_channel,
    )
    router = ContentFetcherRouter(static, browser)
    try:
        acquisition = await router.fetch(sample.target, force_browser=force_browser)
        selected = acquisition.selected
        block_count, replay_total, replay_passed = _parse_and_replay(
            sample, selected.page.body, selected.page.final_url, selected.page.content_type
        )
        outcome = AcquisitionSampleOutcome(
            sample_id=sample.id,
            result="success",
            render_mode=selected.render_mode,
            evidence_usable=selected.assessment.evidence_usable,
            block_count=block_count,
            locator_replay_total=replay_total,
            locator_replay_passed=replay_passed,
        )
        detail = {
            "sample_id": sample.id,
            "target": sample.target,
            "final_url": selected.page.final_url,
            "result": "success",
            "render_mode": selected.render_mode.value,
            "fallback_reason": acquisition.fallback_reason,
            "block_count": block_count,
            "locator_replay_passed": replay_passed,
            "locator_replay_total": replay_total,
            "attempts": [
                {
                    "render_mode": attempt.render_mode.value,
                    "fetcher": attempt.fetcher,
                    "status_code": attempt.page.status_code,
                    "evidence_usable": attempt.assessment.evidence_usable,
                    "assessment_reason": attempt.assessment.reason,
                    "block_count": attempt.assessment.block_count,
                    "metadata": getattr(attempt.page, "metadata", {}),
                }
                for attempt in acquisition.attempts
            ],
        }
        return outcome, detail
    except (FetchFailure, httpx.HTTPError, URLSecurityError) as error:
        code = getattr(error, "code", type(error).__name__)
        outcome = AcquisitionSampleOutcome(sample_id=sample.id, result="failed", error_code=code)
        return outcome, {"sample_id": sample.id, "target": sample.target, "result": "failed", "error_code": code, "error": str(error)}


def _run_local_sample(sample: PageSample, root: Path) -> tuple[AcquisitionSampleOutcome, dict[str, Any]]:
    path = (root / sample.target).resolve()
    try:
        path.relative_to(root.resolve())
    except ValueError as error:
        raise ValueError(f"sample path escapes project root: {sample.target}") from error
    body = path.read_bytes()
    block_count, replay_total, replay_passed = _parse_and_replay(sample, body, sample.target)
    usable = block_count > 0
    outcome = AcquisitionSampleOutcome(
        sample_id=sample.id,
        result="success",
        render_mode=RenderMode.SUPPLIED_FILE,
        evidence_usable=usable,
        block_count=block_count,
        locator_replay_total=replay_total,
        locator_replay_passed=replay_passed,
    )
    return outcome, {
        "sample_id": sample.id,
        "target": sample.target,
        "result": "success",
        "render_mode": RenderMode.SUPPLIED_FILE.value,
        "block_count": block_count,
        "locator_replay_passed": replay_passed,
        "locator_replay_total": replay_total,
    }


async def run_samples(
    manifest_path: Path,
    *,
    sample_ids: set[str] | None = None,
    browser_channel: str | None = None,
    force_browser: bool = False,
    root: Path | None = None,
) -> dict[str, Any]:
    root = (root or Path.cwd()).resolve()
    manifest = load_page_sample_manifest(manifest_path)
    selected = [sample for sample in manifest.samples if sample_ids is None or sample.id in sample_ids]
    if sample_ids:
        missing = sample_ids - {sample.id for sample in selected}
        if missing:
            raise ValueError(f"unknown requested sample ids: {sorted(missing)}")

    outcomes: list[AcquisitionSampleOutcome] = []
    details: list[dict[str, Any]] = []
    timeout = httpx.Timeout(30, connect=10)
    async with create_pinned_async_client(timeout=timeout) as client:
        for sample in selected:
            if sample.kind == "rejected_url":
                try:
                    validate_url_syntax(sample.target)
                except URLSecurityError as error:
                    outcomes.append(
                        AcquisitionSampleOutcome(sample_id=sample.id, result="rejected", error_code="url_security")
                    )
                    details.append(
                        {
                            "sample_id": sample.id,
                            "target": sample.target,
                            "result": "rejected",
                            "error_code": "url_security",
                            "error": str(error),
                        }
                    )
                else:
                    outcomes.append(AcquisitionSampleOutcome(sample_id=sample.id, result="failed", error_code="not_rejected"))
                    details.append({"sample_id": sample.id, "target": sample.target, "result": "failed", "error_code": "not_rejected"})
            elif sample.kind.startswith("local_") or sample.kind == "prompt_injection_html":
                outcome, detail = _run_local_sample(sample, root)
                outcomes.append(outcome)
                details.append(detail)
            elif sample.kind in {"static_html", "dynamic_html"}:
                outcome, detail = await _run_web_sample(
                    sample,
                    client,
                    browser_channel=browser_channel,
                    force_browser=force_browser,
                )
                outcomes.append(outcome)
                details.append(detail)
            else:
                outcomes.append(AcquisitionSampleOutcome(sample_id=sample.id, result="failed", error_code="unsupported_sample_kind"))
                details.append(
                    {
                        "sample_id": sample.id,
                        "target": sample.target,
                        "result": "failed",
                        "error_code": "unsupported_sample_kind",
                    }
                )

    score = score_acquisition_run(manifest, outcomes)
    return {
        **score,
        "browser_channel": browser_channel or "bundled-chromium",
        "force_browser": force_browser,
        "details": details,
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run frozen acquisition page samples")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--sample-ids", help="comma-separated sample ids; omit for the full manifest")
    parser.add_argument("--browser-channel", help="Playwright browser channel, for example chrome")
    parser.add_argument("--force-browser", action="store_true", help="skip static acquisition for browser smoke tests")
    parser.add_argument("--output", type=Path)
    return parser


def main() -> int:
    args = _parser().parse_args()
    sample_ids = {item.strip() for item in args.sample_ids.split(",") if item.strip()} if args.sample_ids else None
    result = asyncio.run(
        run_samples(
            args.manifest,
            sample_ids=sample_ids,
            browser_channel=args.browser_channel,
            force_browser=args.force_browser,
        )
    )
    if args.output:
        write_score(args.output, result)
    print(
        json.dumps(
            {
                "outcomes": result["outcome_count"],
                "evaluated_gates": result["evaluated_gate_count"],
                "all_evaluated_gates_passed": result["all_evaluated_gates_passed"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
