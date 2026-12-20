"""Validate Golden source-type coverage before running live acquisition."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class BenchmarkCoverageSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    registry: Path
    dimensions: dict[str, list[str]]


class GoldenCoverageSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str
    benchmarks: list[BenchmarkCoverageSpec]
    end_to_end_gates: dict[str, float | int]
    notes: list[str] = Field(default_factory=list)


def load_coverage_spec(path: Path) -> GoldenCoverageSpec:
    return GoldenCoverageSpec.model_validate_json(path.read_text(encoding="utf-8"))


def build_coverage_matrix(spec: GoldenCoverageSpec, *, root: Path) -> dict[str, Any]:
    benchmark_results: list[dict[str, Any]] = []
    all_classified = True
    all_dimensions_present = True
    for benchmark in spec.benchmarks:
        registry_path = (root / benchmark.registry).resolve()
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        sources = registry["sources"]
        source_types = Counter(source["type"] for source in sources)
        classified_types = {
            source_type
            for accepted_types in benchmark.dimensions.values()
            for source_type in accepted_types
        }
        unclassified = sorted(set(source_types) - classified_types)
        dimensions = []
        for name, accepted_types in benchmark.dimensions.items():
            matching_sources = [
                source for source in sources if source["type"] in set(accepted_types)
            ]
            dimensions.append(
                {
                    "name": name,
                    "source_count": len(matching_sources),
                    "source_ids": [source["id"] for source in matching_sources],
                    "source_types": sorted({source["type"] for source in matching_sources}),
                    "present": bool(matching_sources),
                }
            )
        benchmark_result = {
            "benchmark": benchmark.id,
            "registry": str(benchmark.registry).replace("\\", "/"),
            "source_count": len(sources),
            "unique_url_count": len({source["url"] for source in sources}),
            "source_type_counts": dict(sorted(source_types.items())),
            "dimensions": dimensions,
            "dimension_coverage_rate": (
                sum(item["present"] for item in dimensions) / len(dimensions)
                if dimensions
                else 0.0
            ),
            "unclassified_source_types": unclassified,
        }
        all_classified = all_classified and not unclassified
        all_dimensions_present = all_dimensions_present and all(
            item["present"] for item in dimensions
        )
        benchmark_results.append(benchmark_result)
    return {
        "version": spec.version,
        "status": "passed" if all_classified and all_dimensions_present else "failed",
        "all_source_types_classified": all_classified,
        "all_required_dimensions_present_in_goldens": all_dimensions_present,
        "end_to_end_gates": spec.end_to_end_gates,
        "benchmarks": benchmark_results,
        "notes": spec.notes,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--spec",
        type=Path,
        default=Path("evals/acquisition/golden_coverage_v0.1.json"),
    )
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = build_coverage_matrix(load_coverage_spec(args.spec), root=Path.cwd())
    serialized = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(serialized + "\n", encoding="utf-8")
    else:
        print(serialized)
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
