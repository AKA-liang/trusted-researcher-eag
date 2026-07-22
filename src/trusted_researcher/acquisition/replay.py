"""Replay every parsed locator against immutable task artifacts."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any
from uuid import UUID

from .contracts import HTMLLocator, ImageLocator, OfficeLocator, PDFLocator, TextLocator
from .html_blocks import replay_html_locator
from .image_extractor import replay_image_locator, replay_image_locators
from .office_documents import replay_office_locator
from .pdf_extractor import replay_pdf_locator, replay_pdf_locators
from .text_blocks import replay_text_locator
from ..environment import load_env_file
from ..task_store import TaskStore


def replay_block(raw: bytes, block: dict[str, Any]) -> dict[str, Any]:
    locator = block["locator"]
    if locator.get("kind") == "html_dom":
        result = replay_html_locator(raw, HTMLLocator.model_validate(locator))
    elif locator.get("kind") == "text_offset":
        result = replay_text_locator(raw, TextLocator.model_validate(locator))
    elif locator.get("kind") == "pdf_page_region":
        result = replay_pdf_locator(raw, PDFLocator.model_validate(locator))
    elif locator.get("kind") == "office_xml_item":
        result = replay_office_locator(raw, OfficeLocator.model_validate(locator))
    elif locator.get("kind") == "image_region":
        result = replay_image_locator(raw, ImageLocator.model_validate(locator))
    else:
        return {"block_id": block["id"], "matched": False, "reason": "unsupported_locator_kind"}
    return {"block_id": block["id"], "matched": result.matched, "reason": result.reason}


def replay_task(task_id: UUID, *, persist: bool = True) -> dict[str, Any]:
    load_env_file(Path(".env"))
    with TaskStore() as store:
        block_documents = store.load_json_artifacts(task_id, "parsed_blocks")
        by_artifact: dict[UUID, list[dict[str, Any]]] = {}
        for document in block_documents:
            for block in document:
                by_artifact.setdefault(UUID(block["artifact_id"]), []).append(block)
        failures: list[dict[str, Any]] = []
        replayed = 0
        for artifact_id, blocks in by_artifact.items():
            raw = store.load_artifact_bytes(task_id, artifact_id)
            pdf_blocks = [block for block in blocks if block["locator"].get("kind") == "pdf_page_region"]
            pdf_results = replay_pdf_locators(
                raw,
                [PDFLocator.model_validate(block["locator"]) for block in pdf_blocks],
            )
            replay_rows = [
                {"block_id": block["id"], "matched": result.matched, "reason": result.reason}
                for block, result in zip(pdf_blocks, pdf_results, strict=True)
            ]
            image_blocks = [block for block in blocks if block["locator"].get("kind") == "image_region"]
            image_results = replay_image_locators(
                raw,
                [ImageLocator.model_validate(block["locator"]) for block in image_blocks],
            )
            replay_rows.extend(
                {"block_id": block["id"], "matched": result.matched, "reason": result.reason}
                for block, result in zip(image_blocks, image_results, strict=True)
            )
            replay_rows.extend(
                replay_block(raw, block)
                for block in blocks
                if block["locator"].get("kind") not in {"pdf_page_region", "image_region"}
            )
            for replay in replay_rows:
                replayed += 1
                if not replay["matched"]:
                    failures.append({"artifact_id": str(artifact_id), **replay})
        result = {
            "schema_version": "0.1.0",
            "task_id": str(task_id),
            "artifact_count": len(by_artifact),
            "replay_total": replayed,
            "replay_passed": replayed - len(failures),
            "replay_rate": round((replayed - len(failures)) / replayed, 6) if replayed else None,
            "passed": replayed > 0 and not failures,
            "failures": failures,
        }
        if persist:
            store.save_json(
                task_id=task_id,
                artifact_kind="locator_replay_report",
                filename="locator-replay-report.json",
                value=result,
                sensitivity="public",
            )
            store.append_event(
                task_id,
                "locators.replayed",
                "acquisition-replay",
                {"replay_total": replayed, "replay_failed": len(failures)},
            )
        return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Replay all task evidence locators")
    parser.add_argument("--task-id", type=UUID, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--no-persist", action="store_true")
    args = parser.parse_args()
    result = replay_task(args.task_id, persist=not args.no_persist)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: result[key] for key in ("task_id", "replay_total", "replay_passed", "passed")}, ensure_ascii=False))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
