from pathlib import Path

from trusted_researcher.acquisition.golden_coverage import (
    build_coverage_matrix,
    load_coverage_spec,
)


def test_all_golden_source_types_are_classified_into_required_dimensions() -> None:
    root = Path(__file__).resolve().parents[2]
    spec = load_coverage_spec(root / "evals/acquisition/golden_coverage_v0.1.json")
    result = build_coverage_matrix(spec, root=root)
    assert result["status"] == "passed"
    assert result["all_source_types_classified"]
    assert result["all_required_dimensions_present_in_goldens"]
    assert {item["benchmark"]: item["source_count"] for item in result["benchmarks"]} == {
        "G01": 24,
        "G06": 21,
        "G08": 15,
    }


def test_end_to_end_gates_are_not_replaced_by_dimension_presence() -> None:
    root = Path(__file__).resolve().parents[2]
    spec = load_coverage_spec(root / "evals/acquisition/golden_coverage_v0.1.json")
    result = build_coverage_matrix(spec, root=root)
    assert result["end_to_end_gates"]["known_source_discovery_recall_at_20"] == 0.85
    assert result["end_to_end_gates"]["fetched_document_parse_success_rate"] == 0.9
    assert result["end_to_end_gates"]["unreported_failure_count"] == 0
