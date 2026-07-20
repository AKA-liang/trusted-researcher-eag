"""Score owner-authorized web verification without mislabeling it as human review."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from trusted_researcher.acquisition.urls import normalize_url

from .contracts import SourceType


def score_web_verification(verification_path: Path, report_path: Path | None = None) -> dict[str, Any]:
    packet = json.loads(verification_path.read_text(encoding="utf-8"))
    items = packet.get("items", [])
    current_by_url: dict[str, SourceType] = {}
    if report_path:
        report = json.loads(report_path.read_text(encoding="utf-8"))
        current_by_url = {
            normalize_url(item["normalized_url"]): SourceType(item["assessment"]["source_type"])
            for item in report.get("counterevidence_candidates", [])
        }

    initial_correct = 0
    current_correct = 0
    current_scored = 0
    corrections = []
    missing_urls = []
    for item in items:
        verified = SourceType(item["verified_source_type"])
        initial = SourceType(item["initial_system_source_type"])
        initial_correct += initial == verified
        normalized = normalize_url(item["url"])
        current = current_by_url.get(normalized)
        if current is None:
            if report_path:
                missing_urls.append(normalized)
        else:
            current_scored += 1
            current_correct += current == verified
        if initial != verified:
            corrections.append(
                {
                    "id": item["id"],
                    "url": normalized,
                    "initial": initial.value,
                    "verified": verified.value,
                    "basis": item["basis"],
                }
            )

    reviewed_count = len(items)
    initial_accuracy = initial_correct / reviewed_count if reviewed_count else None
    current_accuracy = current_correct / current_scored if current_scored else None
    passed = (
        packet.get("owner_authorized") is True
        and reviewed_count >= 10
        and current_scored == reviewed_count
        and current_accuracy is not None
        and current_accuracy >= 0.9
        and not missing_urls
    )
    return {
        "schema_version": "0.1.0",
        "task_id": packet.get("task_id"),
        "reviewer_type": packet.get("reviewer_type"),
        "owner_authorized": packet.get("owner_authorized"),
        "reviewed_count": reviewed_count,
        "initial_correct_count": initial_correct,
        "initial_accuracy": initial_accuracy,
        "current_scored_count": current_scored,
        "current_correct_count": current_correct,
        "current_accuracy": current_accuracy,
        "missing_urls": missing_urls,
        "corrections": corrections,
        "passed": passed,
        "governance_note": (
            "This is owner-authorized AI web verification, not a human blind review. "
            "It closes the task-specific calibration gate but is not a generalization estimate for future tasks."
        ),
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Score an owner-authorized AI web verification packet")
    parser.add_argument("--verification", type=Path, required=True)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--output", type=Path)
    return parser


def main() -> int:
    args = _parser().parse_args()
    result = score_web_verification(args.verification, args.report)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
