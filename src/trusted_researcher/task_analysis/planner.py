"""Compose an analysis plan from the question and the data actually available."""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any
from uuid import UUID

from ..governance import (
    ModelAccessRequest,
    ModelDeployment,
    Sensitivity,
    decide_model_access,
)

from .contracts import AdaptiveAnalysisPlan, AnalysisStep, TaskWorkspaceSnapshot


def build_adaptive_analysis_plan(
    *, workspace: TaskWorkspaceSnapshot, spec: Any
) -> AdaptiveAnalysisPlan:
    profile = workspace.profile
    signals = profile.signals
    families = ["evidence_synthesis"]
    selected: list[tuple[str, str, list[str], list[str], str, list[str], str]] = [
        (
            "evidence_triangulation",
            "Measure how claims can be triangulated across sources, dimensions, and evidence intents.",
            ["source_inventory", "evidence_blocks"],
            ["source_count>=1", "evidence_block_count>=1"],
            "triangulation_matrix",
            ["do_not_count_discovery_only_as_evidence", "preserve_source_and_block_provenance"],
            "Every research question needs a source/evidence coverage baseline.",
        ),
        (
            "source_independence",
            "Separate page count from publisher-domain and likely independence coverage.",
            ["source_inventory"],
            ["source_count>=1"],
            "source_independence_summary",
            ["never_treat_same_domain_as_independent", "report_unknown_independence"],
            "Prevents many pages from one publisher being mistaken for corroboration.",
        ),
    ]
    rejected: list[dict[str, str]] = []

    def add(
        condition: bool,
        method: str,
        objective: str,
        inputs: list[str],
        prerequisites: list[str],
        output: str,
        rules: list[str],
        rationale: str,
        family: str,
        rejection: str,
    ) -> None:
        if condition:
            selected.append((method, objective, inputs, prerequisites, output, rules, rationale))
            if family not in families:
                families.append(family)
        else:
            rejected.append({"method": method, "reason": rejection})

    add(
        profile.date_mention_count > 0 or signals.get("asks_change_or_latest", False),
        "temporal_sequence",
        "Build an event sequence and distinguish requested events, later updates, and future plans.",
        ["evidence_blocks"],
        ["date_mention_count>=1"],
        "timeline",
        ["sort_by_explicit_date_only", "future_dates_are_not_observed_events", "retain_source_locator"],
        "The question or acquired corpus has a temporal dimension.",
        "temporal",
        "No temporal signal or explicit date was found.",
    )
    add(
        profile.numeric_mention_count >= 2,
        "quantitative_inventory",
        "Inventory quantities, units, dates, and measurement bases before any aggregation.",
        ["evidence_blocks"],
        ["numeric_mention_count>=2"],
        "quantitative_fact_table",
        ["do_not_aggregate_incompatible_units", "do_not_infer_missing_denominators", "retain_exact_context"],
        "The corpus contains enough numeric mentions to justify structured extraction.",
        "quantitative",
        "Fewer than two numeric mentions were found.",
    )
    add(
        signals.get("asks_comparison", False) or profile.entity_count >= 2 or profile.dimension_count >= 2,
        "comparison_frame",
        "Construct comparison axes from research dimensions and show missing cells explicitly.",
        ["research_dimensions", "evidence_blocks"],
        ["dimension_count>=2"],
        "comparison_matrix",
        ["do_not_force_false_equivalence", "empty_cells_remain_missing", "use_same_metric_definition_per_column"],
        "The question or plan contains multiple subjects or dimensions.",
        "comparative",
        "The task has no defensible comparison axis.",
    )
    add(
        profile.counterevidence_block_count > 0 or profile.limitation_block_count > 0,
        "contradiction_boundary",
        "Map support, counterevidence, limitations, and unresolved conflicts.",
        ["evidence_blocks"],
        ["counter_or_limitation_blocks>=1"],
        "contradiction_boundary_map",
        ["opposition_is_not_automatic_refutation", "preserve_scope_and_time", "surface_unresolved_conflict"],
        "Adversarial evidence is present and must not disappear inside a summary.",
        "adversarial",
        "No counterevidence or limitation block is available.",
    )
    add(
        signals.get("asks_causal_impact", False),
        "causal_hypothesis_map",
        "Separate observed co-movement, proposed mechanisms, confounders, and evidence needed for causal attribution.",
        ["evidence_blocks", "research_dimensions"],
        ["asks_causal_impact=true"],
        "causal_hypothesis_map",
        ["correlation_is_not_causation", "list_confounders", "label_unverified_mechanisms"],
        "The user asks about impact, cause, or shock rather than description alone.",
        "causal",
        "The question does not ask for causal or impact analysis.",
    )
    add(
        signals.get("asks_future_or_scenario", False),
        "scenario_boundary",
        "Separate observed facts, announced plans, assumptions, scenarios, and trigger conditions.",
        ["evidence_blocks"],
        ["asks_future_or_scenario=true"],
        "scenario_boundary_table",
        ["future_plan_is_not_current_fact", "state_assumptions", "no_point_forecast_without_model_and_data"],
        "The question includes a future event, forecast, or post-event impact.",
        "scenario",
        "The question has no future or scenario component.",
    )
    add(
        profile.tabular_artifact_count > 0,
        "tabular_diagnostics",
        "Profile table schemas, missing values, comparable fields, and candidate metrics.",
        ["artifact_catalog", "evidence_blocks"],
        ["tabular_artifact_count>=1"],
        "tabular_quality_profile",
        ["validate_units_and_periods", "report_missingness", "do_not_coerce_text_to_numbers_silently"],
        "At least one spreadsheet or delimited table is available.",
        "tabular",
        "No tabular artifact is available.",
    )
    steps = [
        AnalysisStep(
            id=f"A{index:02d}",
            method=value[0],
            objective=value[1],
            input_datasets=value[2],
            prerequisites=value[3],
            output_kind=value[4],
            validation_rules=value[5],
            rationale=value[6],
        )
        for index, value in enumerate(selected, start=1)
    ]
    return AdaptiveAnalysisPlan(
        question=workspace.question,
        problem_families=families,
        data_profile=profile,
        steps=steps,
        rejected_methods=rejected,
        stop_conditions=[
            "every selected method has either completed or produced an explicit prerequisite gap",
            "every analytical row retains source/block or dataset provenance",
            "conflicts, missing comparison cells, future assumptions, and incompatible units remain visible",
            "additional analysis no longer changes a material conclusion or resolves a blocking gap",
        ],
        planner_kind="deterministic_fallback",
    )


_METHOD_FAMILY = {
    "evidence_triangulation": "evidence_synthesis",
    "source_independence": "evidence_synthesis",
    "temporal_sequence": "temporal",
    "quantitative_inventory": "quantitative",
    "comparison_frame": "comparative",
    "contradiction_boundary": "adversarial",
    "causal_hypothesis_map": "causal",
    "scenario_boundary": "scenario",
    "tabular_diagnostics": "tabular",
}


def _all_method_templates(
    workspace: TaskWorkspaceSnapshot,
    spec: Any,
) -> dict[str, AnalysisStep]:
    profile = workspace.profile.model_copy(
        update={
            "date_mention_count": max(1, workspace.profile.date_mention_count),
            "numeric_mention_count": max(2, workspace.profile.numeric_mention_count),
            "tabular_artifact_count": max(1, workspace.profile.tabular_artifact_count),
            "counterevidence_block_count": max(
                1, workspace.profile.counterevidence_block_count
            ),
            "dimension_count": max(2, workspace.profile.dimension_count),
            "entity_count": max(2, workspace.profile.entity_count),
            "signals": {
                **workspace.profile.signals,
                "asks_comparison": True,
                "asks_change_or_latest": True,
                "asks_causal_impact": True,
                "asks_future_or_scenario": True,
            },
        }
    )
    synthetic = workspace.model_copy(update={"profile": profile})
    return {
        step.method: step
        for step in build_adaptive_analysis_plan(
            workspace=synthetic,
            spec=spec,
        ).steps
    }


def _method_prerequisite_met(
    method: str,
    workspace: TaskWorkspaceSnapshot,
) -> bool:
    profile = workspace.profile
    return {
        "evidence_triangulation": profile.evidence_block_count >= 1,
        "source_independence": profile.source_count >= 1,
        "temporal_sequence": profile.date_mention_count >= 1,
        "quantitative_inventory": profile.numeric_mention_count >= 2,
        "comparison_frame": profile.dimension_count >= 2 or profile.entity_count >= 2,
        "contradiction_boundary": (
            profile.counterevidence_block_count > 0
            or profile.limitation_block_count > 0
        ),
        "causal_hypothesis_map": (
            profile.evidence_block_count > 0 and profile.dimension_count > 0
        ),
        "scenario_boundary": profile.evidence_block_count > 0,
        "tabular_diagnostics": profile.tabular_artifact_count > 0,
    }.get(method, False)


def refine_adaptive_analysis_plan(
    *,
    task_id: UUID,
    workspace: TaskWorkspaceSnapshot,
    spec: Any,
    provider: Any,
    store: Any,
) -> AdaptiveAnalysisPlan:
    """Let the model recognize semantics, then enforce deterministic capabilities.

    The model can select only registered methods.  It cannot relax method
    prerequisites, validation rules, or the two universal evidence checks.
    Any model or validation failure returns the deterministic plan.
    """

    baseline = build_adaptive_analysis_plan(workspace=workspace, spec=spec)
    templates = _all_method_templates(workspace, spec)
    decision = decide_model_access(
        ModelAccessRequest(
            sensitivity=Sensitivity(spec.sensitivity),
            deployment=ModelDeployment.REMOTE_SHARED,
            sends_raw_content=False,
            task_owner_authorized=spec.owner_authorized,
            data_minimized=True,
        )
    )
    if not decision.allowed:
        store.append_event(
            task_id,
            "research.analysis.planner_fallback",
            "task-analysis",
            {"reason": decision.reason_code, "stage": "model_access"},
        )
        return baseline
    input_value = {
        "schema_version": "0.1.0",
        "question": workspace.question,
        "data_profile": workspace.profile.model_dump(mode="json"),
        "research_dimensions": [
            item.get("record", item)
            for item in workspace.records.get("research_dimensions", [])
        ],
        "registered_methods": {
            name: {
                "objective": step.objective,
                "prerequisites": step.prerequisites,
                "validation_rules": step.validation_rules,
            }
            for name, step in templates.items()
        },
        "deterministic_baseline_methods": [
            step.method for step in baseline.steps
        ],
    }
    input_id, _, _ = store.save_json(
        task_id=task_id,
        artifact_kind="task_analysis_planner_input",
        filename="task-analysis-planner-input.json",
        value=input_value,
        sensitivity=spec.sensitivity,
        parent_artifact_id=workspace.catalog_artifact_id,
    )
    system_prompt = (
        "Select appropriate analytical methods for one research question. "
        "Return JSON only with selected_methods (array of registered method names), "
        "problem_families (array), and rationales (object keyed by method). "
        "Do not invent methods, facts, evidence, or results. Selection is provisional: "
        "deterministic prerequisite checks and validation rules cannot be overridden."
    )
    prompt_hash = hashlib.sha256(system_prompt.encode()).hexdigest()
    model_run_id = store.start_model_run(
        task_id=task_id,
        provider=provider.name,
        model=provider.model,
        purpose="task_adaptive_analysis_planning",
        prompt_template_sha256=prompt_hash,
        input_artifact_ids=[input_id],
        raw_sensitive_data_sent=False,
        policy_decision=decision.model_dump(mode="json"),
        request_metadata={
            "thinking_enabled": getattr(provider, "thinking_enabled", False),
            "reasoning_effort": getattr(provider, "reasoning_effort", None),
        },
    )
    started = time.monotonic()
    response = None
    output_id = None
    try:
        response = provider.generate_json(
            system_prompt=system_prompt,
            user_prompt=json.dumps(input_value, ensure_ascii=False),
            max_tokens=5000,
        )
        output_id, _, _ = store.save_json(
            task_id=task_id,
            artifact_kind="task_analysis_planner_model_output",
            filename="task-analysis-planner-model-output.json",
            value={
                "payload": response.content,
                "diagnostics": {
                    "request_id": response.request_id,
                    "thinking_enabled": response.thinking_enabled,
                    "reasoning_effort": response.reasoning_effort,
                },
            },
            sensitivity=spec.sensitivity,
            parent_artifact_id=input_id,
        )
        payload = response.content
        if not isinstance(payload, dict):
            raise ValueError("analysis planner response must be an object")
        requested = payload.get("selected_methods")
        if not isinstance(requested, list) or not all(
            isinstance(item, str) for item in requested
        ):
            raise ValueError("selected_methods must be an array of strings")
        unknown = set(requested) - set(templates)
        if unknown:
            raise ValueError(f"unregistered analysis methods: {sorted(unknown)}")
        baseline_methods = [step.method for step in baseline.steps]
        ordered_methods = list(dict.fromkeys([*baseline_methods, *requested]))
        accepted_methods = [
            method
            for method in ordered_methods
            if _method_prerequisite_met(method, workspace)
        ][:10]
        rationales = payload.get("rationales", {})
        if not isinstance(rationales, dict):
            rationales = {}
        steps = [
            templates[method].model_copy(
                update={
                    "id": f"A{index:02d}",
                    "rationale": str(
                        rationales.get(method, templates[method].rationale)
                    )[:1000],
                }
            )
            for index, method in enumerate(accepted_methods, start=1)
        ]
        if len(steps) < 2:
            raise ValueError("model-refined plan lost universal evidence methods")
        rejected = [
            item
            for item in baseline.rejected_methods
            if item["method"] not in accepted_methods
        ]
        rejected.extend(
            {
                "method": method,
                "reason": "Model requested the method, but actual data prerequisites were not met.",
            }
            for method in requested
            if method not in accepted_methods
        )
        refined_plan = AdaptiveAnalysisPlan(
            question=workspace.question,
            problem_families=list(
                dict.fromkeys(_METHOD_FAMILY[step.method] for step in steps)
            ),
            data_profile=workspace.profile,
            steps=steps,
            rejected_methods=rejected,
            stop_conditions=baseline.stop_conditions,
            planner_kind="model_refined",
            planner_provider=provider.name,
            planner_model=provider.model,
        )
        store.finish_model_run(
            task_id=task_id,
            model_run_id=model_run_id,
            output_artifact_id=output_id,
            latency_ms=(time.monotonic() - started) * 1000,
            input_tokens=response.input_tokens,
            prompt_cache_hit_tokens=response.prompt_cache_hit_tokens,
            prompt_cache_miss_tokens=response.prompt_cache_miss_tokens,
            output_tokens=response.output_tokens,
            total_tokens=response.total_tokens,
            estimated_cost=None,
            cost_currency=None,
            cost_basis=None,
        )
        return refined_plan
    except Exception as error:
        store.finish_model_run(
            task_id=task_id,
            model_run_id=model_run_id,
            output_artifact_id=output_id,
            latency_ms=(time.monotonic() - started) * 1000,
            input_tokens=response.input_tokens if response is not None else None,
            prompt_cache_hit_tokens=(
                response.prompt_cache_hit_tokens if response is not None else None
            ),
            prompt_cache_miss_tokens=(
                response.prompt_cache_miss_tokens if response is not None else None
            ),
            output_tokens=response.output_tokens if response is not None else None,
            total_tokens=response.total_tokens if response is not None else None,
            estimated_cost=None,
            cost_currency=None,
            cost_basis=None,
            error_code=type(error).__name__,
        )
        store.append_event(
            task_id,
            "research.analysis.planner_fallback",
            "task-analysis",
            {
                "reason": type(error).__name__,
                "message": str(error)[:1000],
                "stage": "model_refinement",
            },
        )
        return baseline
