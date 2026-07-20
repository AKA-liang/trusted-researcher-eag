"""Score human source-type calibration packets without exposing system confidence first."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any

from .contracts import SourceType


def evaluate_calibration(path: Path, *, minimum_labels: int = 10, minimum_accuracy: float = 0.9) -> dict[str, Any]:
    packet = json.loads(path.read_text(encoding="utf-8"))
    labeled = []
    invalid = []
    for item in packet.get("items", []):
        human = item.get("human_source_type")
        if human is None or not str(human).strip():
            continue
        try:
            human_type = SourceType(human)
            system_type = SourceType(item["system_source_type"])
        except (KeyError, ValueError):
            invalid.append(item.get("sample_id", "unknown"))
            continue
        labeled.append((item, system_type, human_type))
    correct = sum(system_type == human_type for _, system_type, human_type in labeled)
    accuracy = correct / len(labeled) if labeled else None
    disagreements = [
        {
            "sample_id": item["sample_id"],
            "url": item["url"],
            "system_source_type": system_type.value,
            "human_source_type": human_type.value,
            "human_notes": item.get("human_notes"),
        }
        for item, system_type, human_type in labeled
        if system_type != human_type
    ]
    human_counts = Counter(human_type.value for _, _, human_type in labeled)
    enough_labels = len(labeled) >= minimum_labels
    accuracy_passed = accuracy is not None and accuracy >= minimum_accuracy
    return {
        "schema_version": "0.1.0",
        "task_id": packet.get("task_id"),
        "sample_item_count": len(packet.get("items", [])),
        "labeled_count": len(labeled),
        "invalid_label_sample_ids": invalid,
        "correct_count": correct,
        "accuracy": accuracy,
        "human_source_type_counts": dict(sorted(human_counts.items())),
        "disagreements": disagreements,
        "minimum_labels": minimum_labels,
        "minimum_accuracy": minimum_accuracy,
        "gates": {
            "enough_valid_labels": enough_labels and not invalid,
            "classification_accuracy": accuracy_passed,
        },
        "status": "passed" if enough_labels and accuracy_passed and not invalid else "pending_or_failed",
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Score a human source classification calibration packet")
    parser.add_argument("--review", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--minimum-labels", type=int, default=10)
    parser.add_argument("--minimum-accuracy", type=float, default=0.9)
    return parser


def main() -> int:
    args = _parser().parse_args()
    result = evaluate_calibration(
        args.review,
        minimum_labels=args.minimum_labels,
        minimum_accuracy=args.minimum_accuracy,
    )
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "passed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
