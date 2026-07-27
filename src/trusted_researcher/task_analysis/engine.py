"""Execute a composable analysis plan without manufacturing unsupported facts."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Any, Callable
from urllib.parse import urlsplit
from uuid import UUID

from .contracts import (
    AdaptiveAnalysisPlan,
    AnalysisExecutionBundle,
    TaskWorkspaceSnapshot,
)
from .planner import _method_prerequisite_met


_DATE = re.compile(
    r"\b(?:19|20)\d{2}[-/.年](?:0?[1-9]|1[0-2])(?:[-/.月](?:0?[1-9]|[12]\d|3[01])日?)?\b"
)
_NUMBER = re.compile(
    r"(?<!\w)([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(%|％|万|亿|兆|million|billion)?",
    re.I,
)
_FUTURE = re.compile(
    r"\b(?:plan(?:s|ned|ning)?|target(?:s|ed)?|expect(?:s|ed)?|forecast|guidance|will|may)\b|"
    r"计划|目标|预计|预期|预测|将会|可能|规划"
)


def _records(workspace: TaskWorkspaceSnapshot, name: str) -> list[dict[str, Any]]:
    return [item.get("record", item) for item in workspace.records.get(name, [])]


def _blocks(workspace: TaskWorkspaceSnapshot) -> list[dict[str, Any]]:
    return _records(workspace, "evidence_blocks")


def _domain(url: str) -> str:
    return (urlsplit(url).hostname or "").casefold()


def _triangulation(workspace: TaskWorkspaceSnapshot) -> dict[str, Any]:
    matrix: dict[str, dict[str, set[str]]] = defaultdict(
        lambda: defaultdict(set)
    )
    block_counts: Counter[str] = Counter()
    for block in _blocks(workspace):
        url = str(block.get("source_url") or "")
        domain = str(block.get("registrable_domain") or _domain(url))
        intents = block.get("intents") or ["unknown"]
        dimensions = block.get("dimension_ids") or ["unassigned"]
        for dimension in dimensions:
            block_counts[str(dimension)] += 1
            for intent in intents:
                matrix[str(dimension)][str(intent)].add(domain)
    return {
        "rows": [
            {
                "dimension_id": dimension,
                "block_count": block_counts[dimension],
                "domains_by_intent": {
                    intent: sorted(domains)
                    for intent, domains in sorted(intents.items())
                },
            }
            for dimension, intents in sorted(matrix.items())
        ],
        "interpretation_guard": "domain coverage is not proof that sources are independent or correct",
    }


def _source_independence(workspace: TaskWorkspaceSnapshot) -> dict[str, Any]:
    sources = _records(workspace, "source_inventory")
    by_domain: Counter[str] = Counter()
    for source in sources:
        if source.get("status") != "fetched":
            continue
        by_domain[str(source.get("registrable_domain") or "unknown")] += 1
    return {
        "fetched_page_count": sum(by_domain.values()),
        "publisher_domain_count": len(by_domain),
        "pages_by_domain": dict(sorted(by_domain.items())),
        "interpretation_guard": "publisher domains are a conservative proxy, not a complete ownership graph",
    }


def _timeline(workspace: TaskWorkspaceSnapshot) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for block in _blocks(workspace):
        text = str(block.get("text") or "")
        for value in _DATE.findall(text):
            rows.append(
                {
                    "date_text": value,
                    "status": "future_plan" if _FUTURE.search(text) else "observed_or_historical_reference",
                    "context": text[:1000],
                    "source_url": block.get("source_url"),
                    "block_id": block.get("id"),
                    "locator": block.get("locator"),
                }
            )
    rows.sort(key=lambda item: (item["date_text"], str(item.get("source_url"))))
    return {
        "rows": rows,
        "future_plan_count": sum(item["status"] == "future_plan" for item in rows),
        "interpretation_guard": "a date mention is not automatically the publication or event date",
    }


def _quantitative(workspace: TaskWorkspaceSnapshot) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for block in _blocks(workspace):
        text = str(block.get("text") or "")
        for match in _NUMBER.finditer(text):
            rows.append(
                {
                    "value_text": match.group(1),
                    "unit_hint": match.group(2),
                    "context": text[max(0, match.start() - 120) : match.end() + 180],
                    "source_url": block.get("source_url"),
                    "block_id": block.get("id"),
                    "locator": block.get("locator"),
                }
            )
    return {
        "rows": rows,
        "aggregation_performed": False,
        "interpretation_guard": "values remain an inventory until metric, unit, period, and denominator are reconciled",
    }


def _comparison(workspace: TaskWorkspaceSnapshot) -> dict[str, Any]:
    dimensions = _records(workspace, "research_dimensions")
    blocks = _blocks(workspace)
    rows = []
    for dimension in dimensions:
        dimension_id = str(dimension.get("id"))
        matching = [
            block for block in blocks if dimension_id in (block.get("dimension_ids") or [])
        ]
        rows.append(
            {
                "dimension_id": dimension_id,
                "label": dimension.get("label"),
                "research_goal": dimension.get("research_goal"),
                "evidence_block_count": len(matching),
                "publisher_domains": sorted(
                    {
                        str(block.get("registrable_domain") or "")
                        for block in matching
                        if block.get("registrable_domain")
                    }
                ),
                "missing": not matching,
            }
        )
    return {
        "rows": rows,
        "interpretation_guard": "dimensions define analysis axes; they do not imply subjects are equivalent",
    }


def _contradictions(workspace: TaskWorkspaceSnapshot) -> dict[str, Any]:
    rows = [
        {
            "block_id": block.get("id"),
            "dimension_ids": block.get("dimension_ids"),
            "intents": block.get("intents"),
            "text": block.get("text"),
            "source_url": block.get("source_url"),
            "locator": block.get("locator"),
        }
        for block in _blocks(workspace)
        if set(block.get("intents") or []) & {"counterevidence", "limitation"}
    ]
    return {
        "rows": rows,
        "interpretation_guard": "counterevidence and limitations require claim-level adjudication",
    }


def _causal(workspace: TaskWorkspaceSnapshot) -> dict[str, Any]:
    grouped: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(
        lambda: {"support": [], "counterevidence": [], "limitation": []}
    )
    for block in _blocks(workspace):
        for dimension in block.get("dimension_ids") or ["unassigned"]:
            for intent in block.get("intents") or []:
                if intent in grouped[str(dimension)]:
                    grouped[str(dimension)][intent].append(
                        {
                            "block_id": block.get("id"),
                            "source_url": block.get("source_url"),
                            "text": str(block.get("text") or "")[:800],
                        }
                    )
    return {
        "dimensions": grouped,
        "causal_effect_estimated": False,
        "required_for_causal_estimate": [
            "explicit treatment/event timing",
            "defined outcome metric and baseline",
            "comparison/counterfactual design",
            "confounder assessment",
        ],
    }


def _scenario(workspace: TaskWorkspaceSnapshot) -> dict[str, Any]:
    rows = []
    for block in _blocks(workspace):
        text = str(block.get("text") or "")
        category = "announced_plan_or_assumption" if _FUTURE.search(text) else "observed_or_historical"
        if category == "announced_plan_or_assumption" or _DATE.search(text):
            rows.append(
                {
                    "category": category,
                    "text": text[:1000],
                    "source_url": block.get("source_url"),
                    "block_id": block.get("id"),
                    "locator": block.get("locator"),
                }
            )
    return {
        "rows": rows,
        "point_forecast_produced": False,
        "interpretation_guard": "plans and scenarios are analytically relevant but are not current observed facts",
    }


def _tabular(workspace: TaskWorkspaceSnapshot) -> dict[str, Any]:
    artifacts = _records(workspace, "artifact_catalog")
    rows = [
        {
            "artifact_id": item.get("artifact_id"),
            "artifact_kind": item.get("artifact_kind"),
            "content_type": item.get("content_type"),
            "byte_length": item.get("byte_length"),
            "source_url": item.get("source_url"),
        }
        for item in artifacts
        if any(
            marker in str(item.get("content_type") or "").casefold()
            for marker in ("csv", "spreadsheet", "excel")
        )
    ]
    return {
        "rows": rows,
        "interpretation_guard": "schema and cell-level diagnostics require the normalized table dataset",
    }


_EXECUTORS: dict[str, Callable[[TaskWorkspaceSnapshot], dict[str, Any]]] = {
    "evidence_triangulation": _triangulation,
    "source_independence": _source_independence,
    "temporal_sequence": _timeline,
    "quantitative_inventory": _quantitative,
    "comparison_frame": _comparison,
    "contradiction_boundary": _contradictions,
    "causal_hypothesis_map": _causal,
    "scenario_boundary": _scenario,
    "tabular_diagnostics": _tabular,
}


def execute_analysis_plan(
    *,
    task_id: UUID,
    spec: Any,
    workspace: TaskWorkspaceSnapshot,
    plan: AdaptiveAnalysisPlan,
    store: Any,
) -> AnalysisExecutionBundle:
    plan_input_id, _, _ = store.save_json(
        task_id=task_id,
        artifact_kind="task_analysis_plan_input",
        filename="task-analysis-plan-input.json",
        value={
            "question": workspace.question,
            "workspace_catalog_artifact_id": str(workspace.catalog_artifact_id),
            "profile": workspace.profile.model_dump(mode="json"),
        },
        sensitivity=spec.sensitivity,
        parent_artifact_id=workspace.catalog_artifact_id,
    )
    plan_artifact_id, _, _ = store.save_json(
        task_id=task_id,
        artifact_kind="task_analysis_plan",
        filename="task-analysis-plan.json",
        value=plan.model_dump(mode="json"),
        sensitivity=spec.sensitivity,
        parent_artifact_id=plan_input_id,
    )
    plan_id = store.save_task_analysis_plan(
        task_id=task_id,
        question=workspace.question,
        data_profile=workspace.profile.model_dump(mode="json"),
        plan=plan.model_dump(mode="json"),
        planner_kind=plan.planner_kind,
        planner_provider=plan.planner_provider,
        planner_model=plan.planner_model,
        input_artifact_id=plan_input_id,
        output_artifact_id=plan_artifact_id,
    )
    dataset_ids = {
        item.logical_name: item.dataset_id for item in workspace.datasets
    }
    results: list[dict[str, Any]] = []
    artifact_ids: list[UUID] = []
    completed = skipped = failed = 0
    for step in plan.steps:
        executor = _EXECUTORS.get(step.method)
        if not _method_prerequisite_met(step.method, workspace):
            value = {
                "step": step.model_dump(mode="json"),
                "status": "skipped",
                "error_code": "analysis_prerequisite_not_met",
                "data_profile": workspace.profile.model_dump(mode="json"),
            }
            status = "skipped"
            skipped += 1
        elif executor is None:
            value = {
                "step": step.model_dump(mode="json"),
                "status": "skipped",
                "error_code": "analysis_method_unavailable",
            }
            status = "skipped"
            skipped += 1
        else:
            try:
                output = executor(workspace)
                value = {
                    "schema_version": "0.1.0",
                    "task_id": str(task_id),
                    "step": step.model_dump(mode="json"),
                    "status": "completed",
                    "output": output,
                }
                status = "completed"
                completed += 1
            except Exception as error:
                value = {
                    "step": step.model_dump(mode="json"),
                    "status": "failed",
                    "error_code": type(error).__name__,
                    "error": str(error)[:1000],
                }
                status = "failed"
                failed += 1
        result_id, _, result_digest = store.save_json(
            task_id=task_id,
            artifact_kind="task_analysis_result",
            filename=f"task-analysis-{step.id}-{step.method}.json",
            value=value,
            sensitivity=spec.sensitivity,
            parent_artifact_id=plan_artifact_id,
        )
        artifact_ids.append(result_id)
        results.append(value)
        store.register_task_dataset(
            task_id=task_id,
            logical_name=f"analysis_{step.id.casefold()}_{step.method}",
            dataset_kind="analysis_result",
            schema_definition={
                "type": "object",
                "fields": {
                    "step": {"types": ["object"]},
                    "status": {"types": ["string"]},
                    "output": {"types": ["object"]},
                },
            },
            records=[
                {
                    "record_key": "result",
                    "record": value,
                    "provenance": {
                        "plan_artifact_id": str(plan_artifact_id),
                        "input_dataset_ids": [
                            str(dataset_ids[name])
                            for name in step.input_datasets
                            if name in dataset_ids
                        ],
                    },
                    "quality": {
                        "validation_rules": step.validation_rules,
                        "unsupported_conclusion_added": False,
                    },
                }
            ],
            source_artifact_ids=[
                item.data_artifact_id
                for item in workspace.datasets
                if item.logical_name in step.input_datasets
            ],
            data_artifact_id=result_id,
            content_sha256=result_digest,
            quality_summary={
                "row_count": 1,
                "analysis_status": status,
                "method": step.method,
                "queryable": True,
            },
            status="ready" if status == "completed" else "degraded",
        )
        checks = {
            "provenance_required": True,
            "unsupported_conclusion_added": False,
            "validation_rules": step.validation_rules,
        }
        store.save_task_analysis_run(
            task_id=task_id,
            plan_id=plan_id,
            step_id=step.id,
            method=step.method,
            status=status,
            input_dataset_ids=[
                dataset_ids[name]
                for name in step.input_datasets
                if name in dataset_ids
            ],
            result_artifact_id=result_id,
            result_summary={
                "output_kind": step.output_kind,
                "row_count": len(value.get("output", {}).get("rows", [])),
            },
            quality_checks=checks,
            error_code=value.get("error_code"),
        )
    final_status = (
        "failed" if failed and not completed else "completed_with_gaps" if failed or skipped else "completed"
    )
    store.finish_task_analysis_plan(
        task_id=task_id, plan_id=plan_id, status=final_status
    )
    store.append_event(
        task_id,
        "research.analysis.completed",
        "task-analysis",
        {
            "plan_id": str(plan_id),
            "status": final_status,
            "completed_step_count": completed,
            "skipped_step_count": skipped,
            "failed_step_count": failed,
        },
    )
    return AnalysisExecutionBundle(
        task_id=task_id,
        plan_id=plan_id,
        plan_artifact_id=plan_artifact_id,
        result_artifact_ids=artifact_ids,
        results=results,
        completed_step_count=completed,
        skipped_step_count=skipped,
        failed_step_count=failed,
        status=final_status,
    )
