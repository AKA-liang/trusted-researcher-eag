"""Contracts for data-aware analysis plans and task workspaces."""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class TaskDataProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artifact_count: int = Field(ge=0)
    source_count: int = Field(ge=0)
    evidence_block_count: int = Field(ge=0)
    dimension_count: int = Field(ge=0)
    language_count: int = Field(ge=0)
    date_mention_count: int = Field(ge=0)
    numeric_mention_count: int = Field(ge=0)
    tabular_artifact_count: int = Field(ge=0)
    counterevidence_block_count: int = Field(ge=0)
    limitation_block_count: int = Field(ge=0)
    entity_count: int = Field(ge=0)
    content_types: dict[str, int] = Field(default_factory=dict)
    signals: dict[str, bool] = Field(default_factory=dict)


class DatasetDescriptor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dataset_id: UUID
    logical_name: str
    dataset_kind: str
    version: int = Field(ge=1)
    row_count: int = Field(ge=0)
    data_artifact_id: UUID
    content_sha256: str
    schema_definition: dict[str, Any]
    quality_summary: dict[str, Any]


class TaskWorkspaceSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.1.0"] = "0.1.0"
    task_id: UUID
    question: str
    datasets: list[DatasetDescriptor]
    profile: TaskDataProfile
    records: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    catalog_artifact_id: UUID


class AnalysisStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^A\d{2}$")
    method: str
    objective: str
    input_datasets: list[str] = Field(min_length=1)
    prerequisites: list[str] = Field(default_factory=list)
    output_kind: str
    validation_rules: list[str] = Field(min_length=1)
    rationale: str


class AdaptiveAnalysisPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.1.0"] = "0.1.0"
    question: str
    problem_families: list[str] = Field(min_length=1)
    data_profile: TaskDataProfile
    steps: list[AnalysisStep] = Field(min_length=2, max_length=10)
    rejected_methods: list[dict[str, str]] = Field(default_factory=list)
    stop_conditions: list[str] = Field(min_length=3)
    planner_kind: Literal["deterministic_fallback", "model_refined", "human"]
    planner_provider: str | None = None
    planner_model: str | None = None

    @model_validator(mode="after")
    def unique_steps(self) -> "AdaptiveAnalysisPlan":
        ids = [step.id for step in self.steps]
        if len(ids) != len(set(ids)):
            raise ValueError("analysis step IDs must be unique")
        return self


class AnalysisExecutionBundle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.1.0"] = "0.1.0"
    task_id: UUID
    plan_id: UUID
    plan_artifact_id: UUID
    result_artifact_ids: list[UUID]
    results: list[dict[str, Any]]
    completed_step_count: int = Field(ge=0)
    skipped_step_count: int = Field(ge=0)
    failed_step_count: int = Field(ge=0)
    status: Literal["completed", "completed_with_gaps", "failed"]
