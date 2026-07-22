from pathlib import Path

from trusted_researcher.acquisition.contracts import RenderMode
from trusted_researcher.acquisition.evaluation import (
    AcquisitionSampleOutcome,
    load_frozen_baseline,
    load_page_sample_manifest,
    score_acquisition_run,
    verify_frozen_baseline,
)


ROOT = Path(__file__).parents[2]
EVALS = ROOT / "evals" / "acquisition"


def test_cursor_baseline_files_are_frozen() -> None:
    baseline = load_frozen_baseline(EVALS / "baselines" / "cursor-teams-privacy-v0.1.json")
    result = verify_frozen_baseline(baseline, ROOT)
    assert result["passed"]
    assert len(result["files"]) == 4


def test_partial_cohort_is_not_reported_as_a_pass() -> None:
    manifest = load_page_sample_manifest(EVALS / "page_samples_v0.1.json")
    score = score_acquisition_run(
        manifest,
        [
            AcquisitionSampleOutcome(
                sample_id="G06-07",
                result="success",
                render_mode=RenderMode.HTTP,
                evidence_usable=True,
                block_count=4,
                locator_replay_total=4,
                locator_replay_passed=4,
            )
        ],
    )
    assert score["metrics"]["static_evidence_usable_rate"] == 1.0
    assert score["gates"]["static_evidence_usable_rate"]["status"] == "not_evaluated"
    assert score["gates"]["locator_replay_rate"]["status"] == "pass"
    assert score["all_evaluated_gates_passed"] is False
    assert score["all_required_gates_passed"] is False
    assert score["run_status"] == "incomplete"


def test_failed_selected_sample_cannot_produce_a_green_overall_status() -> None:
    manifest = load_page_sample_manifest(EVALS / "dynamic_pages_v0.2.json")
    score = score_acquisition_run(
        manifest,
        [AcquisitionSampleOutcome(sample_id="G06-03", result="failed", error_code="browser_error")],
    )
    assert score["all_currently_evaluated_gates_passed"] is True
    assert score["all_evaluated_gates_passed"] is False
    assert score["all_required_gates_passed"] is False
    assert score["unexpected_failure_count"] == 1
    assert score["run_status"] == "failed"


def test_security_gate_requires_every_rejected_sample() -> None:
    manifest = load_page_sample_manifest(EVALS / "page_samples_v0.1.json")
    rejected = [sample for sample in manifest.samples if sample.kind == "rejected_url"]
    outcomes = [AcquisitionSampleOutcome(sample_id=sample.id, result="rejected", error_code="url_security") for sample in rejected]
    score = score_acquisition_run(manifest, outcomes)
    assert score["metrics"]["ssrf_rejected_rate"] == 1.0
    assert score["gates"]["ssrf_rejected_rate"]["status"] == "pass"
    assert score["metrics"]["search_snippet_evidence_count"] == 0


def test_robots_denial_is_visible_but_not_counted_as_allowed_access() -> None:
    manifest = load_page_sample_manifest(EVALS / "dynamic_pages_v0.2.json")
    outcomes = [
        AcquisitionSampleOutcome(
            sample_id=sample.id,
            result="failed" if index == 0 else "success",
            render_mode=None if index == 0 else RenderMode.HTTP,
            evidence_usable=index != 0,
            block_count=0 if index == 0 else 3,
            error_code="robots_denied" if index == 0 else None,
        )
        for index, sample in enumerate(manifest.samples)
    ]
    score = score_acquisition_run(manifest, outcomes)
    assert score["metrics"]["dynamic_policy_excluded_count"] == 1
    assert score["metrics"]["dynamic_eligible_count"] == 10
    assert score["metrics"]["dynamic_evidence_usable_rate"] == 1.0
    assert score["gates"]["dynamic_evidence_usable_rate"]["status"] == "pass"
