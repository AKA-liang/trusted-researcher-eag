"""Build a task-local logical database from immutable acquisition artifacts."""

from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any
from uuid import UUID

from .contracts import DatasetDescriptor, TaskDataProfile, TaskWorkspaceSnapshot


_DATE = re.compile(
    r"\b(?:19|20)\d{2}[-/.年](?:0?[1-9]|1[0-2])(?:[-/.月](?:0?[1-9]|[12]\d|3[01])日?)?\b"
)
_NUMBER = re.compile(
    r"(?<!\w)[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
    r"(?:%|％|万|亿|兆|million|billion)?",
    re.I,
)


def _schema(records: list[dict[str, Any]]) -> dict[str, Any]:
    fields: dict[str, set[str]] = {}
    for item in records[:500]:
        record = item.get("record", item)
        for key, value in record.items():
            kind = (
                "null"
                if value is None
                else "boolean"
                if isinstance(value, bool)
                else "integer"
                if isinstance(value, int)
                else "number"
                if isinstance(value, float)
                else "array"
                if isinstance(value, list)
                else "object"
                if isinstance(value, dict)
                else "string"
            )
            fields.setdefault(str(key), set()).add(kind)
    return {
        "type": "object",
        "fields": {
            key: {"types": sorted(values)}
            for key, values in sorted(fields.items())
        },
        "inference_sample_size": min(500, len(records)),
    }


def _quality(records: list[dict[str, Any]]) -> dict[str, Any]:
    keys = [str(item.get("record_key", "")) for item in records]
    return {
        "row_count": len(records),
        "unique_record_key_count": len(set(keys)),
        "duplicate_record_key_count": len(keys) - len(set(keys)),
        "missing_record_key_count": sum(not value for value in keys),
        "queryable": True,
        "raw_source_preserved": True,
    }


def materialize_task_workspace(
    *,
    task_id: UUID,
    spec: Any,
    plan: Any,
    evidence_sources: list[Any],
    store: Any,
) -> TaskWorkspaceSnapshot:
    artifact_catalog = store.list_artifact_catalog(task_id)
    source_records: list[dict[str, Any]] = []
    block_records: list[dict[str, Any]] = []
    source_artifact_ids: list[UUID] = []
    content_types: Counter[str] = Counter()
    languages: set[str] = set()
    date_count = 0
    number_count = 0
    counter_count = 0
    limitation_count = 0
    for source_index, source in enumerate(evidence_sources, start=1):
        source_value = source.model_dump(mode="json")
        source_records.append(
            {
                "record_key": (
                    str(source.raw_artifact_id)
                    if source.raw_artifact_id
                    else f"source-{source_index:05d}"
                ),
                "record": source_value,
                "provenance": {
                    "raw_artifact_id": (
                        str(source.raw_artifact_id) if source.raw_artifact_id else None
                    ),
                    "parsed_blocks_artifact_id": (
                        str(source.parsed_blocks_artifact_id)
                        if source.parsed_blocks_artifact_id
                        else None
                    ),
                },
                "quality": {
                    "status": source.status,
                    "replayable_block_count": source.replayable_block_count,
                },
            }
        )
        if source.raw_artifact_id:
            source_artifact_ids.append(source.raw_artifact_id)
        if source.content_type:
            content_types[source.content_type] += 1
        language = source.language_metadata.get("primary_language")
        if language:
            languages.add(str(language))
        if source.status != "fetched" or not source.parsed_blocks_artifact_id:
            continue
        try:
            values = json.loads(
                store.load_artifact_bytes(task_id, source.parsed_blocks_artifact_id)
            )
        except (UnicodeError, json.JSONDecodeError):
            continue
        if not isinstance(values, list):
            continue
        source_url = source.final_url or source.requested_url
        for block_index, raw in enumerate(values, start=1):
            if not isinstance(raw, dict):
                continue
            text = str(raw.get("text") or "")
            date_count += len(_DATE.findall(text))
            number_count += len(_NUMBER.findall(text))
            intents = [item.value for item in source.intents]
            counter_count += int("counterevidence" in intents)
            limitation_count += int("limitation" in intents)
            block_records.append(
                {
                    "record_key": str(raw.get("id") or f"{source_index}-{block_index}"),
                    "record": {
                        **raw,
                        "source_url": source_url,
                        "registrable_domain": source.registrable_domain,
                        "dimension_ids": list(source.dimension_ids),
                        "intents": intents,
                    },
                    "provenance": {
                        "raw_artifact_id": (
                            str(source.raw_artifact_id)
                            if source.raw_artifact_id
                            else None
                        ),
                        "parsed_blocks_artifact_id": str(
                            source.parsed_blocks_artifact_id
                        ),
                        "locator": raw.get("locator"),
                    },
                    "quality": {
                        "locator_replay_admitted": source.status == "fetched",
                        "discovery_only": False,
                    },
                }
            )
    dimension_records = [
        {
            "record_key": dimension.id,
            "record": dimension.model_dump(mode="json"),
            "provenance": {"plan_id": str(plan.plan_id)},
            "quality": {"planner_provider": plan.planner_provider},
        }
        for dimension in plan.dimensions
    ]
    catalog_records = [
        {
            "record_key": item["artifact_id"],
            "record": item,
            "provenance": {"task_id": str(task_id)},
            "quality": {"immutable": True},
        }
        for item in artifact_catalog
    ]
    datasets_to_build = [
        ("artifact_catalog", "artifact_catalog", catalog_records),
        ("source_inventory", "source_inventory", source_records),
        ("evidence_blocks", "evidence_blocks", block_records),
        ("research_dimensions", "research_dimensions", dimension_records),
    ]
    descriptors: list[DatasetDescriptor] = []
    records_by_name: dict[str, list[dict[str, Any]]] = {}
    sensitivity = spec.sensitivity
    for logical_name, kind, records in datasets_to_build:
        payload = {
            "schema_version": "0.1.0",
            "task_id": str(task_id),
            "logical_name": logical_name,
            "records": records,
        }
        artifact_id, _, digest = store.save_json(
            task_id=task_id,
            artifact_kind="task_dataset",
            filename=f"task-dataset-{logical_name}.json",
            value=payload,
            sensitivity=sensitivity,
        )
        source_ids = sorted(set(source_artifact_ids), key=str)
        schema = _schema(records)
        quality = _quality(records)
        dataset_id, dataset_version = store.register_task_dataset(
            task_id=task_id,
            logical_name=logical_name,
            dataset_kind=kind,
            schema_definition=schema,
            records=records,
            source_artifact_ids=source_ids,
            data_artifact_id=artifact_id,
            content_sha256=digest,
            quality_summary=quality,
        )
        descriptors.append(
            DatasetDescriptor(
                dataset_id=dataset_id,
                logical_name=logical_name,
                dataset_kind=kind,
                version=dataset_version,
                row_count=len(records),
                data_artifact_id=artifact_id,
                content_sha256=digest,
                schema_definition=schema,
                quality_summary=quality,
            )
        )
        records_by_name[logical_name] = records
    question = spec.question.casefold()
    profile = TaskDataProfile(
        artifact_count=len(artifact_catalog),
        source_count=len(source_records),
        evidence_block_count=len(block_records),
        dimension_count=len(dimension_records),
        language_count=len(languages),
        date_mention_count=date_count,
        numeric_mention_count=number_count,
        tabular_artifact_count=sum(
            any(marker in (item.get("content_type") or "").casefold() for marker in ("csv", "spreadsheet", "excel"))
            for item in artifact_catalog
        ),
        counterevidence_block_count=counter_count,
        limitation_block_count=limitation_count,
        entity_count=len(spec.subject_entities),
        content_types=dict(content_types),
        signals={
            "asks_comparison": any(term in question for term in ("compare", "comparison", "versus", "vs", "对比", "比较", "横向")),
            "asks_change_or_latest": any(term in question for term in ("latest", "change", "history", "最新", "变化", "历史", "进展")),
            "asks_causal_impact": any(term in question for term in ("impact", "effect", "cause", "冲击", "影响", "原因", "导致")),
            "asks_future_or_scenario": any(term in question for term in ("future", "forecast", "scenario", "after", "未来", "预测", "情景", "上市后", "规划")),
            "has_multilingual_data": len(languages) > 1,
        },
    )
    catalog_value = {
        "schema_version": "0.1.0",
        "task_id": str(task_id),
        "question": spec.question,
        "datasets": [item.model_dump(mode="json") for item in descriptors],
        "profile": profile.model_dump(mode="json"),
        "storage_model": {
            "postgres": "queryable logical datasets and records, isolated by task_id",
            "minio": "immutable raw and derived artifact bytes under tasks/{task_id}",
            "rebuildable": True,
            "physical_database_per_task": False,
        },
    }
    catalog_id, _, _ = store.save_json(
        task_id=task_id,
        artifact_kind="task_data_catalog",
        filename="task-data-catalog.json",
        value=catalog_value,
        sensitivity=sensitivity,
    )
    store.append_event(
        task_id,
        "research.workspace.materialized",
        "task-analysis",
        {
            "catalog_artifact_id": str(catalog_id),
            "dataset_count": len(descriptors),
            "evidence_block_count": profile.evidence_block_count,
        },
    )
    return TaskWorkspaceSnapshot(
        task_id=task_id,
        question=spec.question,
        datasets=descriptors,
        profile=profile,
        records=records_by_name,
        catalog_artifact_id=catalog_id,
    )


def materialize_report_datasets(
    *,
    task_id: UUID,
    spec: Any,
    report: Any,
    wiki_snapshot: Any,
    store: Any,
) -> UUID:
    """Add verified report and Wiki projections to the same task database."""

    report_value = report.model_dump(mode="json")
    wiki_value = wiki_snapshot.model_dump(mode="json")
    datasets = [
        (
            "verified_claims",
            "claims",
            [
                {
                    "record_key": str(
                        row.get("claim_id")
                        or row.get("external_id")
                        or f"claim-{index:05d}"
                    ),
                    "record": row,
                    "provenance": {
                        "final_report_artifact_id": str(
                            wiki_snapshot.source_report_artifact_id
                        )
                    },
                    "quality": {
                        "publication_status": report_value["status"],
                        "verified_claim": True,
                    },
                }
                for index, row in enumerate(report_value.get("answer", []), start=1)
            ],
        ),
        (
            "conflicts_and_boundaries",
            "conflicts",
            [
                {
                    "record_key": f"conflict-{index:05d}",
                    "record": row,
                    "provenance": {
                        "final_report_artifact_id": str(
                            wiki_snapshot.source_report_artifact_id
                        )
                    },
                    "quality": {"requires_reader_visibility": True},
                }
                for index, row in enumerate(
                    report_value.get("contradictions_and_boundaries", []),
                    start=1,
                )
            ],
        ),
        (
            "wiki_pages",
            "wiki_pages",
            [
                {
                    "record_key": str(row["slug"]),
                    "record": row,
                    "provenance": {
                        "source_report_artifact_id": str(
                            wiki_snapshot.source_report_artifact_id
                        ),
                        "compiler_version": wiki_value["compiler_version"],
                    },
                    "quality": {"lint_passed": bool(wiki_value["lint"]["passed"])},
                }
                for row in wiki_value.get("pages", [])
            ],
        ),
    ]
    for logical_name, dataset_kind, records in datasets:
        value = {
            "schema_version": "0.1.0",
            "task_id": str(task_id),
            "logical_name": logical_name,
            "records": records,
        }
        artifact_id, _, digest = store.save_json(
            task_id=task_id,
            artifact_kind="task_dataset",
            filename=f"task-dataset-{logical_name}.json",
            value=value,
            sensitivity=spec.sensitivity,
            parent_artifact_id=wiki_snapshot.source_report_artifact_id,
        )
        store.register_task_dataset(
            task_id=task_id,
            logical_name=logical_name,
            dataset_kind=dataset_kind,
            schema_definition=_schema(records),
            records=records,
            source_artifact_ids=[wiki_snapshot.source_report_artifact_id],
            data_artifact_id=artifact_id,
            content_sha256=digest,
            quality_summary=_quality(records),
        )
    final_catalog = {
        "schema_version": "0.1.0",
        "task_id": str(task_id),
        "question": spec.question,
        "datasets": store.get_task_data_catalog(task_id),
        "storage_model": {
            "postgres": "queryable versioned task datasets and analysis runs",
            "minio": "immutable raw, normalized, analytical, and report artifacts",
            "rebuildable": True,
            "physical_database_per_task": False,
        },
    }
    catalog_id, _, _ = store.save_json(
        task_id=task_id,
        artifact_kind="task_data_catalog",
        filename="task-data-catalog-final.json",
        value=final_catalog,
        sensitivity=spec.sensitivity,
        parent_artifact_id=wiki_snapshot.source_report_artifact_id,
    )
    store.append_event(
        task_id,
        "research.workspace.report_datasets_materialized",
        "task-analysis",
        {
            "catalog_artifact_id": str(catalog_id),
            "dataset_count": len(final_catalog["datasets"]),
        },
    )
    return catalog_id
