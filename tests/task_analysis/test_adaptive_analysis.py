from types import SimpleNamespace
from uuid import uuid4

from trusted_researcher.llm import StructuredModelResponse
from trusted_researcher.task_analysis.contracts import (
    DatasetDescriptor,
    TaskDataProfile,
    TaskWorkspaceSnapshot,
)
from trusted_researcher.task_analysis.engine import _quantitative, _timeline
from trusted_researcher.task_analysis.planner import (
    build_adaptive_analysis_plan,
    refine_adaptive_analysis_plan,
)


def _workspace(
    *,
    profile: TaskDataProfile,
    question: str = "What is supported?",
    block_text: str = "",
) -> TaskWorkspaceSnapshot:
    datasets = []
    records = {}
    for logical_name, kind in (
        ("artifact_catalog", "artifact_catalog"),
        ("source_inventory", "source_inventory"),
        ("evidence_blocks", "evidence_blocks"),
        ("research_dimensions", "research_dimensions"),
    ):
        datasets.append(
            DatasetDescriptor(
                dataset_id=uuid4(),
                logical_name=logical_name,
                dataset_kind=kind,
                version=1,
                row_count=1 if logical_name == "evidence_blocks" and block_text else 0,
                data_artifact_id=uuid4(),
                content_sha256="a" * 64,
                schema_definition={},
                quality_summary={},
            )
        )
        records[logical_name] = []
    if block_text:
        records["evidence_blocks"] = [
            {
                "record_key": "b1",
                "record": {
                    "id": "b1",
                    "text": block_text,
                    "source_url": "https://example.test/source",
                    "dimension_ids": ["D01"],
                    "intents": ["support"],
                    "locator": {"kind": "text_line", "line": 1},
                },
            }
        ]
    return TaskWorkspaceSnapshot(
        task_id=uuid4(),
        question=question,
        datasets=datasets,
        profile=profile,
        records=records,
        catalog_artifact_id=uuid4(),
    )


def _profile(**updates: object) -> TaskDataProfile:
    values = {
        "artifact_count": 1,
        "source_count": 1,
        "evidence_block_count": 1,
        "dimension_count": 1,
        "language_count": 1,
        "date_mention_count": 0,
        "numeric_mention_count": 0,
        "tabular_artifact_count": 0,
        "counterevidence_block_count": 0,
        "limitation_block_count": 0,
        "entity_count": 1,
        "content_types": {"text/html": 1},
        "signals": {},
    }
    values.update(updates)
    return TaskDataProfile.model_validate(values)


def test_plan_keeps_only_universal_methods_when_data_has_no_special_signal() -> None:
    plan = build_adaptive_analysis_plan(
        workspace=_workspace(profile=_profile()),
        spec=SimpleNamespace(),
    )

    assert [step.method for step in plan.steps] == [
        "evidence_triangulation",
        "source_independence",
    ]
    assert "causal_hypothesis_map" in {
        item["method"] for item in plan.rejected_methods
    }


def test_plan_composes_methods_from_question_signals_and_available_data() -> None:
    profile = _profile(
        dimension_count=3,
        entity_count=2,
        date_mention_count=4,
        numeric_mention_count=8,
        counterevidence_block_count=2,
        signals={
            "asks_comparison": True,
            "asks_change_or_latest": True,
            "asks_causal_impact": True,
            "asks_future_or_scenario": True,
        },
    )
    plan = build_adaptive_analysis_plan(
        workspace=_workspace(
            profile=profile,
            question="Compare the impact after a future listing",
        ),
        spec=SimpleNamespace(),
    )

    methods = {step.method for step in plan.steps}
    assert {
        "temporal_sequence",
        "quantitative_inventory",
        "comparison_frame",
        "contradiction_boundary",
        "causal_hypothesis_map",
        "scenario_boundary",
    } <= methods


def test_timeline_and_numbers_preserve_future_boundary_and_do_not_aggregate() -> None:
    workspace = _workspace(
        profile=_profile(date_mention_count=1, numeric_mention_count=2),
        block_text="The company plans to reach 10,000 units by 2028-12-31, from 5,000.",
    )

    timeline = _timeline(workspace)
    quantities = _quantitative(workspace)

    assert timeline["rows"][0]["status"] == "future_plan"
    assert quantities["aggregation_performed"] is False
    assert {row["value_text"] for row in quantities["rows"]} >= {
        "10,000",
        "5,000",
    }


class _PlannerStore:
    def __init__(self) -> None:
        self.finished: list[dict[str, object]] = []
        self.events: list[tuple[str, dict[str, object]]] = []

    def save_json(self, **_: object) -> tuple[object, str, str]:
        return uuid4(), "object-key", "a" * 64

    def start_model_run(self, **_: object) -> object:
        return uuid4()

    def finish_model_run(self, **values: object) -> None:
        self.finished.append(values)

    def append_event(
        self,
        _task_id: object,
        event_type: str,
        _actor: str,
        payload: dict[str, object],
    ) -> None:
        self.events.append((event_type, payload))


class _PlannerProvider:
    name = "test-provider"
    model = "test-model"
    thinking_enabled = True
    reasoning_effort = "high"

    def generate_json(self, **_: object) -> StructuredModelResponse:
        return StructuredModelResponse(
            content={
                "selected_methods": ["causal_hypothesis_map"],
                "problem_families": ["causal"],
                "rationales": {
                    "causal_hypothesis_map": "The semantics ask for an effect mechanism."
                },
            },
            model=self.model,
            request_id="test-request",
            latency_ms=1,
            input_tokens=20,
            prompt_cache_hit_tokens=0,
            prompt_cache_miss_tokens=20,
            output_tokens=10,
            total_tokens=30,
            finish_reason="stop",
            thinking_enabled=True,
            reasoning_effort="high",
        )


def test_model_can_recognize_semantics_but_cannot_bypass_registered_methods() -> None:
    workspace = _workspace(
        profile=_profile(),
        question="Assess whether the event could transmit through supply and pricing channels.",
    )
    store = _PlannerStore()

    plan = refine_adaptive_analysis_plan(
        task_id=workspace.task_id,
        workspace=workspace,
        spec=SimpleNamespace(
            sensitivity="public",
            owner_authorized=False,
        ),
        provider=_PlannerProvider(),
        store=store,
    )

    assert plan.planner_kind == "model_refined"
    assert plan.planner_provider == "test-provider"
    assert "causal_hypothesis_map" in {step.method for step in plan.steps}
    assert store.finished[-1].get("error_code") is None
