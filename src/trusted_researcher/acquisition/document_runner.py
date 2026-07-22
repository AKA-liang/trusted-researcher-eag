"""Acquire real PDF samples into task storage and evaluate the document path."""

from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from publicsuffix2 import get_sld

from ..environment import load_env_file
from ..task_store import TaskStore
from .evaluation import PageSample, load_page_sample_manifest
from .http_fetcher import FetchFailure, SafeHTTPFetcher
from .network import create_pinned_async_client
from .pdf_extractor import PDFExtractionError, extract_pdf_blocks, render_pdf_page, replay_pdf_locators
from .security import HostResolver, ResilientHostResolver


def _allowed_domain(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    return get_sld(host) or host


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 6) if denominator else None


def _gate(value: float | None, threshold: float) -> dict[str, Any]:
    if value is None:
        status = "not_evaluated"
    else:
        status = "pass" if value >= threshold else "fail"
    return {"status": status, "value": value, "operator": ">=", "threshold": threshold}


def _render_pages(sample: PageSample, extraction: Any) -> list[int]:
    requested = set(sample.inspect_pages)
    if not requested:
        requested.add(1)
        table_page = next((page.page_number for page in extraction.pages if page.table_row_count), None)
        if table_page:
            requested.add(table_page)
        requested.update(page.page_number for page in extraction.pages if page.extraction_method == "ocr")
    return sorted(page for page in requested if 1 <= page <= extraction.page_count)[:10]


async def _run_sample(
    sample: PageSample,
    *,
    client: httpx.AsyncClient,
    store: TaskStore,
    task_id: UUID,
    enable_ocr: bool,
    resolver: HostResolver,
    resolver_events: list[dict[str, Any]],
    connection_trace: list[dict[str, Any]],
) -> dict[str, Any]:
    detail: dict[str, Any] = {"sample_id": sample.id, "target": sample.target, "result": "failed"}
    raw_artifact_id: UUID | None = None
    fetcher: SafeHTTPFetcher | None = None
    try:
        fetcher = SafeHTTPFetcher(
            client,
            allowed_domains={_allowed_domain(sample.target)},
            max_bytes=50_000_000,
            max_transient_retries=5,
            resolver=resolver,
        )
        page = await fetcher.fetch(sample.target)
        if not page.body.startswith(b"%PDF-"):
            raise PDFExtractionError(
                "not_pdf",
                f"server returned {page.content_type}, not a PDF signature",
            )
        raw_artifact_id, raw_object_key, raw_digest = store.save_artifact(
            task_id=task_id,
            artifact_kind="raw_source_pdf",
            filename=f"{sample.id}.pdf",
            data=page.body,
            content_type="application/pdf",
            sensitivity="public",
            source_url=page.final_url,
            access_policy={"audience": "task_members", "raw_visible": True},
        )
        extraction = extract_pdf_blocks(
            page.body,
            source_id=page.final_url,
            artifact_id=raw_artifact_id,
            enable_ocr=enable_ocr,
        )
        blocks_value = [block.model_dump(mode="json") for block in extraction.blocks]
        parsed_artifact_id, parsed_object_key, parsed_digest = store.save_json(
            task_id=task_id,
            artifact_kind="parsed_blocks",
            filename=f"{sample.id}-pdf-blocks.json",
            value=blocks_value,
            sensitivity="public",
            source_url=page.final_url,
            parent_artifact_id=raw_artifact_id,
            access_policy={"audience": "task_members", "raw_visible": True},
        )
        replay_results = replay_pdf_locators(page.body, [block.locator for block in extraction.blocks])
        rendered: list[dict[str, Any]] = []
        for page_number in _render_pages(sample, extraction):
            try:
                png = render_pdf_page(page.body, page_number)
                render_id, object_key, digest = store.save_artifact(
                    task_id=task_id,
                    artifact_kind="pdf_page_render",
                    filename=f"{sample.id}-page-{page_number}.png",
                    data=png,
                    content_type="image/png",
                    sensitivity="public",
                    source_url=page.final_url,
                    parent_artifact_id=raw_artifact_id,
                    access_policy={"audience": "task_members", "raw_visible": True},
                )
                rendered.append(
                    {
                        "page_number": page_number,
                        "status": "rendered",
                        "artifact_id": str(render_id),
                        "object_key": object_key,
                        "sha256": digest,
                    }
                )
            except PDFExtractionError as error:
                rendered.append({"page_number": page_number, "status": "failed", "error_code": error.code})
        normalized_document = "\n".join(block.normalized_text for block in extraction.blocks).casefold()
        expected_checks = [
            {"text": expected, "matched": expected.casefold() in normalized_document}
            for expected in sample.expected_text
        ]
        ocr_expectation_met = sample.expected_ocr is None or (
            (extraction.ocr_page_count > 0) == sample.expected_ocr
        )
        page_summary = [asdict(item) for item in extraction.pages]
        summary_id, summary_key, summary_digest = store.save_json(
            task_id=task_id,
            artifact_kind="pdf_extraction_report",
            filename=f"{sample.id}-pdf-extraction.json",
            value={
                "sample_id": sample.id,
                "source_url": page.final_url,
                "raw_artifact_id": str(raw_artifact_id),
                "parsed_blocks_artifact_id": str(parsed_artifact_id),
                "page_count": extraction.page_count,
                "block_count": len(extraction.blocks),
                "native_page_count": extraction.native_page_count,
                "ocr_page_count": extraction.ocr_page_count,
                "unusable_page_count": extraction.unusable_page_count,
                "table_row_count": extraction.table_row_count,
                "normalized_character_count": extraction.normalized_character_count,
                "parser_warnings": list(extraction.warnings),
                "pages": page_summary,
                "expected_text_checks": expected_checks,
                "ocr_expectation_met": ocr_expectation_met,
                "locator_replay_total": len(replay_results),
                "locator_replay_passed": sum(item.matched for item in replay_results),
                "renders": rendered,
            },
            sensitivity="public",
            source_url=page.final_url,
            parent_artifact_id=raw_artifact_id,
            access_policy={"audience": "task_members", "raw_visible": True},
        )
        evidence_usable = (
            extraction.evidence_usable
            and all(item["matched"] for item in expected_checks)
            and ocr_expectation_met
        )
        detail.update(
            {
                "result": "success" if evidence_usable else "failed",
                "error_code": None if evidence_usable else "pdf_evidence_unusable",
                "final_url": page.final_url,
                "content_type": page.content_type,
                "content_length": len(page.body),
                "raw_sha256": raw_digest,
                "raw_artifact_id": str(raw_artifact_id),
                "raw_object_key": raw_object_key,
                "parsed_blocks_artifact_id": str(parsed_artifact_id),
                "parsed_blocks_object_key": parsed_object_key,
                "parsed_blocks_sha256": parsed_digest,
                "extraction_report_artifact_id": str(summary_id),
                "extraction_report_object_key": summary_key,
                "extraction_report_sha256": summary_digest,
                "evidence_usable": evidence_usable,
                "page_count": extraction.page_count,
                "native_page_count": extraction.native_page_count,
                "ocr_page_count": extraction.ocr_page_count,
                "unusable_page_count": extraction.unusable_page_count,
                "table_row_count": extraction.table_row_count,
                "block_count": len(extraction.blocks),
                "normalized_character_count": extraction.normalized_character_count,
                "parser_warnings": list(extraction.warnings),
                "locator_replay_total": len(replay_results),
                "locator_replay_passed": sum(item.matched for item in replay_results),
                "expected_text_checks": expected_checks,
                "ocr_expectation_met": ocr_expectation_met,
                "renders": rendered,
            }
        )
    except (FetchFailure, PDFExtractionError, httpx.HTTPError) as error:
        detail["error_code"] = getattr(error, "code", type(error).__name__)
        detail["error"] = str(error)
        if raw_artifact_id is not None:
            detail["raw_artifact_id"] = str(raw_artifact_id)
    detail["network_trace"] = {
        "resolution_events": resolver_events,
        "connection_attempts": connection_trace,
        "request_attempts": fetcher.request_trace if fetcher is not None else [],
    }
    store.append_event(
        task_id,
        "acquisition.pdf.sample.completed",
        "document-runner",
        {
            "sample_id": sample.id,
            "result": detail["result"],
            "error_code": detail.get("error_code"),
            "raw_artifact_id": detail.get("raw_artifact_id"),
        },
    )
    return detail


def score_pdf_run(manifest_id: str, expected_count: int, details: list[dict[str, Any]]) -> dict[str, Any]:
    usable = sum(bool(item.get("evidence_usable")) for item in details)
    replay_total = sum(int(item.get("locator_replay_total", 0)) for item in details)
    replay_passed = sum(int(item.get("locator_replay_passed", 0)) for item in details)
    render_total = sum(len(item.get("renders", [])) for item in details)
    render_passed = sum(
        render["status"] == "rendered" for item in details for render in item.get("renders", [])
    )
    gates = {
        "pdf_evidence_usable_rate": _gate(_rate(usable, expected_count), 0.9),
        "pdf_locator_replay_rate": _gate(_rate(replay_passed, replay_total), 0.99),
        "pdf_visual_render_rate": _gate(_rate(render_passed, render_total), 1.0),
    }
    full_manifest = len(details) == expected_count
    unexpected_failures = sum(item.get("result") != "success" for item in details)
    passed = (
        full_manifest
        and unexpected_failures == 0
        and all(gate["status"] == "pass" for gate in gates.values())
    )
    return {
        "schema_version": "0.1.0",
        "manifest_id": manifest_id,
        "sample_count": expected_count,
        "outcome_count": len(details),
        "run_status": "passed" if passed else ("incomplete" if not full_manifest else "failed"),
        "all_required_gates_passed": passed,
        "unexpected_failure_count": unexpected_failures,
        "metrics": {
            "pdf_evidence_usable_rate": _rate(usable, expected_count),
            "pdf_locator_replay_rate": _rate(replay_passed, replay_total),
            "pdf_visual_render_rate": _rate(render_passed, render_total),
            "locator_replay_total": replay_total,
            "locator_replay_passed": replay_passed,
            "render_total": render_total,
            "render_passed": render_passed,
        },
        "gates": gates,
        "details": details,
    }


async def run_pdf_manifest(
    manifest_path: Path,
    *,
    store: TaskStore,
    task_id: UUID,
    sample_ids: set[str] | None = None,
    enable_ocr: bool = True,
) -> dict[str, Any]:
    manifest = load_page_sample_manifest(manifest_path)
    pdf_samples = [sample for sample in manifest.samples if sample.kind == "pdf"]
    if sample_ids is not None:
        pdf_samples = [sample for sample in pdf_samples if sample.id in sample_ids]
        missing = sample_ids - {sample.id for sample in pdf_samples}
        if missing:
            raise ValueError(f"unknown requested PDF sample ids: {sorted(missing)}")
    if not pdf_samples:
        raise ValueError("manifest has no selected PDF samples")
    details: list[dict[str, Any]] = []
    timeout = httpx.Timeout(connect=10, read=20, write=20, pool=10)
    for sample in pdf_samples:
        resolver = ResilientHostResolver()
        connection_trace: list[dict[str, Any]] = []
        async with create_pinned_async_client(
            timeout=timeout,
            resolver=resolver,
            connection_trace=connection_trace,
        ) as client:
            details.append(
                await _run_sample(
                    sample,
                    client=client,
                    store=store,
                    task_id=task_id,
                    enable_ocr=enable_ocr,
                    resolver=resolver,
                    resolver_events=resolver.events,
                    connection_trace=connection_trace,
                )
            )
    expected_count = len(pdf_samples) if sample_ids is not None else len(pdf_samples)
    return score_pdf_run(manifest.id, expected_count, details)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Acquire and evaluate real PDF samples")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--sample-ids", help="comma-separated PDF sample ids")
    parser.add_argument("--task-id", type=UUID)
    parser.add_argument("--create-task-title")
    parser.add_argument("--actor-id", default="document-runner")
    parser.add_argument("--disable-ocr", action="store_true")
    parser.add_argument("--output", type=Path)
    return parser


def main() -> int:
    args = _parser().parse_args()
    if not args.task_id and not args.create_task_title:
        raise SystemExit("--task-id or --create-task-title is required; PDF runs must be task-scoped")
    load_env_file(Path(".env"))
    selected = {item.strip() for item in args.sample_ids.split(",") if item.strip()} if args.sample_ids else None
    with TaskStore() as store:
        task_id = args.task_id or store.create_task(
            title=args.create_task_title,
            task_type="document_acquisition_validation",
            sensitivity="public",
            created_by=args.actor_id,
            policy={"source_scope": "public", "raw_visible_to_task_members": True},
        )
        result = asyncio.run(
            run_pdf_manifest(
                args.manifest,
                store=store,
                task_id=task_id,
                sample_ids=selected,
                enable_ocr=not args.disable_ocr,
            )
        )
        artifact_id, object_key, digest = store.save_json(
            task_id=task_id,
            artifact_kind="pdf_acquisition_evaluation",
            filename=f"{result['manifest_id']}-result.json",
            value=result,
            sensitivity="public",
            access_policy={"audience": "task_members", "raw_visible": True},
        )
        store.append_event(
            task_id,
            "acquisition.pdf.evaluation.persisted",
            args.actor_id,
            {
                "artifact_id": str(artifact_id),
                "manifest_id": result["manifest_id"],
                "run_status": result["run_status"],
                "sha256": digest,
            },
        )
    receipt = {
        "task_id": str(task_id),
        "artifact_id": str(artifact_id),
        "object_key": object_key,
        "sha256": digest,
    }
    printable = {**result, "task_storage": receipt}
    if args.output == Path("-"):
        print(json.dumps(printable, ensure_ascii=False, indent=2))
    else:
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(printable, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(
            json.dumps(
                {
                    "run_status": result["run_status"],
                    "all_required_gates_passed": result["all_required_gates_passed"],
                    "outcomes": result["outcome_count"],
                    "task_storage": receipt,
                },
                ensure_ascii=False,
            )
        )
    return 0 if result["all_required_gates_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
