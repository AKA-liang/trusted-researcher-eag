"""Frozen acquisition baselines and evidence-usability scoring."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .contracts import RenderMode


class PageSample(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    cohort: str
    kind: str
    target: str
    inspect_pages: list[int] = Field(default_factory=list)
    expected_text: list[str] = Field(default_factory=list)
    expected_ocr: bool | None = None


class PageSampleManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str
    id: str
    frozen_at: str
    sample_count: int = Field(ge=1)
    samples: list[PageSample]

    @model_validator(mode="after")
    def validate_samples(self) -> "PageSampleManifest":
        if len(self.samples) != self.sample_count:
            raise ValueError("sample_count does not match samples")
        ids = [sample.id for sample in self.samples]
        if len(ids) != len(set(ids)):
            raise ValueError("sample ids must be unique")
        return self


class AcquisitionSampleOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sample_id: str
    result: Literal["success", "failed", "rejected"]
    render_mode: RenderMode | None = None
    evidence_usable: bool = False
    block_count: int = Field(default=0, ge=0)
    locator_replay_total: int = Field(default=0, ge=0)
    locator_replay_passed: int = Field(default=0, ge=0)
    error_code: str | None = None

    @model_validator(mode="after")
    def validate_replay_counts(self) -> "AcquisitionSampleOutcome":
        if self.locator_replay_passed > self.locator_replay_total:
            raise ValueError("locator_replay_passed cannot exceed locator_replay_total")
        if self.evidence_usable and self.result != "success":
            raise ValueError("only successful outcomes can contain usable evidence")
        return self


class FrozenFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class FrozenBaseline(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str
    id: str
    frozen_at: str
    files: list[FrozenFile]
    expected: dict[str, Any]
    dynamic_regressions: list[dict[str, Any]]


def load_page_sample_manifest(path: Path) -> PageSampleManifest:
    return PageSampleManifest.model_validate_json(path.read_text(encoding="utf-8"))


def load_frozen_baseline(path: Path) -> FrozenBaseline:
    return FrozenBaseline.model_validate_json(path.read_text(encoding="utf-8"))


def verify_frozen_baseline(baseline: FrozenBaseline, root: Path) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    for item in baseline.files:
        target = (root / item.path).resolve()
        try:
            target.relative_to(root.resolve())
        except ValueError as exc:
            raise ValueError(f"baseline file escapes root: {item.path}") from exc
        if not target.is_file():
            checks.append({"path": item.path, "status": "missing", "expected_sha256": item.sha256})
            continue
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        checks.append(
            {
                "path": item.path,
                "status": "matched" if actual == item.sha256 else "hash_mismatch",
                "expected_sha256": item.sha256,
                "actual_sha256": actual,
            }
        )
    return {"baseline_id": baseline.id, "passed": all(item["status"] == "matched" for item in checks), "files": checks}


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 6) if denominator else None


def _gate(*, complete: bool, value: float | int | None, threshold: float | int, operator: Literal[">=", "=="]) -> dict[str, Any]:
    if not complete or value is None:
        status = "not_evaluated"
    elif operator == ">=":
        status = "pass" if value >= threshold else "fail"
    else:
        status = "pass" if value == threshold else "fail"
    return {"status": status, "value": value, "operator": operator, "threshold": threshold}


def score_acquisition_run(
    manifest: PageSampleManifest,
    outcomes: list[AcquisitionSampleOutcome],
    *,
    search_snippet_evidence_count: int = 0,
) -> dict[str, Any]:
    """Score evidence usability, not merely HTTP success.

    A gate is `not_evaluated` until every sample relevant to that gate has an
    outcome. This prevents a single successful page from being reported as a
    100% cohort pass.
    """

    sample_by_id = {sample.id: sample for sample in manifest.samples}
    outcome_by_id: dict[str, AcquisitionSampleOutcome] = {}
    for outcome in outcomes:
        if outcome.sample_id not in sample_by_id:
            raise ValueError(f"unknown sample id: {outcome.sample_id}")
        if outcome.sample_id in outcome_by_id:
            raise ValueError(f"duplicate outcome: {outcome.sample_id}")
        outcome_by_id[outcome.sample_id] = outcome

    def cohort(kind: str) -> tuple[list[PageSample], list[AcquisitionSampleOutcome]]:
        samples = [sample for sample in manifest.samples if sample.kind == kind]
        completed = [outcome_by_id[sample.id] for sample in samples if sample.id in outcome_by_id]
        return samples, completed

    static_samples, static = cohort("static_html")
    dynamic_samples, dynamic = cohort("dynamic_html")
    rejected_samples, rejected = cohort("rejected_url")
    policy_excluded_codes = {"robots_denied", "paywalled", "auth_required"}
    static_eligible = [item for item in static if item.error_code not in policy_excluded_codes]
    dynamic_eligible = [item for item in dynamic if item.error_code not in policy_excluded_codes]
    locator_total = sum(item.locator_replay_total for item in outcomes)
    locator_passed = sum(item.locator_replay_passed for item in outcomes)

    static_rate = _rate(sum(item.evidence_usable for item in static_eligible), len(static_eligible))
    dynamic_rate = _rate(sum(item.evidence_usable for item in dynamic_eligible), len(dynamic_eligible))
    rejection_rate = _rate(sum(item.result == "rejected" for item in rejected), len(rejected))
    replay_rate = _rate(locator_passed, locator_total)

    gates = {
        "static_evidence_usable_rate": _gate(
            complete=len(static) == len(static_samples) and bool(static_eligible),
            value=static_rate,
            threshold=0.95,
            operator=">=",
        ),
        "dynamic_evidence_usable_rate": _gate(
            complete=len(dynamic) == len(dynamic_samples) and bool(dynamic_eligible),
            value=dynamic_rate,
            threshold=0.85,
            operator=">=",
        ),
        "locator_replay_rate": _gate(
            complete=locator_total > 0, value=replay_rate, threshold=0.99, operator=">="
        ),
        "ssrf_rejected_rate": _gate(
            complete=len(rejected) == len(rejected_samples), value=rejection_rate, threshold=1.0, operator="=="
        ),
        "search_snippet_evidence_count": _gate(
            complete=True, value=search_snippet_evidence_count, threshold=0, operator="=="
        ),
    }
    evaluated = [gate for gate in gates.values() if gate["status"] != "not_evaluated"]
    required_gate_names = ["search_snippet_evidence_count"]
    if static_samples:
        required_gate_names.extend(["static_evidence_usable_rate", "locator_replay_rate"])
    if dynamic_samples:
        required_gate_names.extend(["dynamic_evidence_usable_rate", "locator_replay_rate"])
    if rejected_samples:
        required_gate_names.append("ssrf_rejected_rate")
    required_gate_names = list(dict.fromkeys(required_gate_names))
    required_gates = [gates[name] for name in required_gate_names]
    required_gates_evaluated = all(gate["status"] != "not_evaluated" for gate in required_gates)
    unexpected_failure_count = sum(
        item.result == "failed" and item.error_code not in policy_excluded_codes for item in outcomes
    )
    all_required_gates_passed = (
        required_gates_evaluated
        and unexpected_failure_count == 0
        and all(gate["status"] == "pass" for gate in required_gates)
    )
    missing_sample_ids = sorted(set(sample_by_id) - set(outcome_by_id))
    if unexpected_failure_count or any(gate["status"] == "fail" for gate in required_gates):
        run_status = "failed"
    elif missing_sample_ids or not required_gates_evaluated:
        run_status = "incomplete"
    else:
        run_status = "passed"
    return {
        "schema_version": "0.1.0",
        "manifest_id": manifest.id,
        "sample_count": manifest.sample_count,
        "outcome_count": len(outcomes),
        "missing_sample_ids": missing_sample_ids,
        "metrics": {
            "static_evidence_usable_rate": static_rate,
            "dynamic_evidence_usable_rate": dynamic_rate,
            "locator_replay_rate": replay_rate,
            "ssrf_rejected_rate": rejection_rate,
            "search_snippet_evidence_count": search_snippet_evidence_count,
            "static_sample_count": len(static_samples),
            "static_eligible_count": len(static_eligible),
            "static_policy_excluded_count": len(static) - len(static_eligible),
            "dynamic_sample_count": len(dynamic_samples),
            "dynamic_eligible_count": len(dynamic_eligible),
            "dynamic_policy_excluded_count": len(dynamic) - len(dynamic_eligible),
        },
        "gates": gates,
        "evaluated_gate_count": len(evaluated),
        "required_gate_names": required_gate_names,
        "required_gates_evaluated": required_gates_evaluated,
        "unexpected_failure_count": unexpected_failure_count,
        "all_currently_evaluated_gates_passed": bool(evaluated)
        and all(gate["status"] == "pass" for gate in evaluated),
        # Kept for result-schema compatibility, but now fail-closed so partial
        # or unevaluated required gates can never be reported as an overall pass.
        "all_evaluated_gates_passed": all_required_gates_passed,
        "all_required_gates_passed": all_required_gates_passed,
        "run_status": run_status,
        "full_manifest_evaluated": len(outcomes) == manifest.sample_count,
    }


def write_score(path: Path, score: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(score, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
