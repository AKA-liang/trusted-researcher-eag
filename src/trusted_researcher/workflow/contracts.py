"""Contracts for explicit research workflow stages."""

from __future__ import annotations

from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class WorkflowStage(StrEnum):
    PLANNING = "planning"
    DISCOVERY = "discovery"
    ACQUISITION = "acquisition"
    PARSING = "parsing"
    SOURCE_ASSESSMENT = "source_assessment"
    CLAIM_GENERATION = "claim_generation"
    COUNTEREVIDENCE = "counterevidence"
    VALIDATION = "validation"
    REPORT = "report"


class StageResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    output_artifact_ids: list[UUID] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)
    operation_status: str = Field(default="succeeded", pattern="^(succeeded|degraded)$")


class WorkflowExecutionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: UUID
    workflow_run_id: UUID
    workflow_id: str
    status: str
    completed_stages: list[WorkflowStage]
    skipped_stages: list[WorkflowStage]
    stage_outputs: dict[str, list[UUID]]
