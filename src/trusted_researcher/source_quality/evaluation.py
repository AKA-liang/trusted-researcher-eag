"""Frozen quality gates for source classification and near-duplicate clustering."""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import date
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .classification import classify_source
from .contracts import DomainPolicy, SourceObservation, SourceType
from .fingerprints import DuplicateDocument, cluster_documents


class ClassificationSample(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    url: str
    title: str
    expected_source_type: SourceType


class DuplicateSample(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    expected_cluster: str
    text: str


class EvaluationAcceptance(BaseModel):
    model_config = ConfigDict(extra="forbid")

    minimum_classification_accuracy: float = Field(ge=0, le=1)
    minimum_near_duplicate_f1: float = Field(ge=0, le=1)


class SourceQualityEvaluationManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str
    id: str
    frozen: bool
    as_of: date
    domain_policy: DomainPolicy
    classification_samples: list[ClassificationSample] = Field(min_length=10)
    duplicate_samples: list[DuplicateSample] = Field(min_length=20)
    acceptance: EvaluationAcceptance


def _predicted_clusters(samples: list[DuplicateSample]) -> dict[str, str]:
    clusters = cluster_documents([DuplicateDocument(id=sample.id, text=sample.text) for sample in samples])
    return {member: cluster.id for cluster in clusters for member in cluster.member_ids}


def _pairwise_f1(samples: list[DuplicateSample], predicted: dict[str, str]) -> dict[str, Any]:
    true_positive = false_positive = false_negative = true_negative = 0
    for index, left in enumerate(samples):
        for right in samples[index + 1 :]:
            expected_same = left.expected_cluster == right.expected_cluster
            predicted_same = predicted[left.id] == predicted[right.id]
            if expected_same and predicted_same:
                true_positive += 1
            elif not expected_same and predicted_same:
                false_positive += 1
            elif expected_same and not predicted_same:
                false_negative += 1
            else:
                true_negative += 1
    precision = true_positive / (true_positive + false_positive) if true_positive + false_positive else 0
    recall = true_positive / (true_positive + false_negative) if true_positive + false_negative else 0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0
    return {
        "true_positive": true_positive,
        "false_positive": false_positive,
        "false_negative": false_negative,
        "true_negative": true_negative,
        "precision": precision,
        "recall": recall,
        "f1": f1,
    }


def evaluate_manifest(path: Path) -> dict[str, Any]:
    raw = path.read_bytes()
    manifest = SourceQualityEvaluationManifest.model_validate_json(raw)
    classifications = []
    correct = 0
    for sample in manifest.classification_samples:
        assessment = classify_source(
            SourceObservation(url=sample.url, title=sample.title),
            manifest.domain_policy,
            as_of=manifest.as_of,
        )
        matched = assessment.source_type == sample.expected_source_type
        correct += matched
        classifications.append(
            {
                "id": sample.id,
                "expected": sample.expected_source_type.value,
                "predicted": assessment.source_type.value,
                "matched": matched,
                "reasons": assessment.reasons,
            }
        )
    classification_accuracy = correct / len(manifest.classification_samples)
    predicted = _predicted_clusters(manifest.duplicate_samples)
    duplicate_metrics = _pairwise_f1(manifest.duplicate_samples, predicted)
    gates = {
        "classification_accuracy": (
            classification_accuracy >= manifest.acceptance.minimum_classification_accuracy
        ),
        "near_duplicate_f1": duplicate_metrics["f1"] >= manifest.acceptance.minimum_near_duplicate_f1,
    }
    expected_clusters = len({sample.expected_cluster for sample in manifest.duplicate_samples})
    predicted_clusters = len(set(predicted.values()))
    return {
        "schema_version": "0.1.0",
        "manifest_id": manifest.id,
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
        "frozen": manifest.frozen,
        "classification_sample_count": len(manifest.classification_samples),
        "classification_accuracy": classification_accuracy,
        "classification_results": classifications,
        "duplicate_sample_count": len(manifest.duplicate_samples),
        "expected_independent_cluster_count": expected_clusters,
        "predicted_independent_cluster_count": predicted_clusters,
        "near_duplicate_metrics": duplicate_metrics,
        "predicted_cluster_by_sample": predicted,
        "acceptance": manifest.acceptance.model_dump(mode="json"),
        "gates": gates,
        "passed": manifest.frozen and all(gates.values()),
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Evaluate source quality and duplicate detection gates")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    return parser


def main() -> int:
    args = _parser().parse_args()
    result = evaluate_manifest(args.manifest)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "manifest": result["manifest_id"],
                "classification_accuracy": result["classification_accuracy"],
                "near_duplicate_f1": result["near_duplicate_metrics"]["f1"],
                "passed": result["passed"],
            },
            ensure_ascii=False,
        )
    )
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
