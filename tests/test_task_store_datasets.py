from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

from trusted_researcher.task_store import TaskStore, _prepare_dataset_records


def test_duplicate_dataset_record_keys_are_losslessly_disambiguated() -> None:
    records = [
        {"record_key": "B01", "record": {"text": "first"}},
        {"record_key": "B01", "record": {"text": "second"}},
        {
            "record_key": "B01#duplicate-00000002",
            "record": {"text": "reserved upstream key"},
        },
        {"record_key": "B01", "record": {"text": "third"}},
    ]

    prepared, collision_count = _prepare_dataset_records(records)
    repeated, repeated_collision_count = _prepare_dataset_records(records)

    keys = [item["record_key"] for item in prepared]
    assert collision_count == repeated_collision_count == 2
    assert prepared == repeated
    assert len(keys) == len(set(keys)) == len(records)
    assert keys[0] == "B01"
    assert keys[2] == "B01#duplicate-00000002"
    assert [item["record"]["text"] for item in prepared] == [
        "first",
        "second",
        "reserved upstream key",
        "third",
    ]
    assert prepared[1]["provenance"]["record_key_collision"] == {
        "original_record_key": "B01",
        "occurrence": 2,
        "input_position": 1,
        "strategy": "deterministic_suffix",
    }
    assert prepared[1]["quality"]["record_key_disambiguated"] is True
    assert "provenance" not in records[1]
    assert "quality" not in records[1]


def test_disambiguation_does_not_inject_storage_metadata_into_bare_record() -> None:
    bare = {"record_key": "same", "text": "raw value"}

    prepared, collision_count = _prepare_dataset_records([bare, bare])

    assert collision_count == 1
    assert prepared[0]["record"] == bare
    assert prepared[1]["record"] == bare
    assert "record_key_collision" not in prepared[1]["record"]


class _Context:
    def __init__(self, value: Any = None) -> None:
        self.value = value

    def __enter__(self) -> Any:
        return self.value

    def __exit__(self, *_: object) -> None:
        return None


class _DatasetCursor:
    def __init__(self) -> None:
        self.last_sql = ""
        self.calls: list[tuple[str, tuple[Any, ...] | None]] = []
        self.dataset_id = uuid4()

    def execute(
        self, sql: str, params: tuple[Any, ...] | None = None
    ) -> "_DatasetCursor":
        self.last_sql = " ".join(sql.split())
        self.calls.append((self.last_sql, params))
        return self

    def fetchone(self) -> tuple[Any, ...] | None:
        if self.last_sql.startswith("SELECT id, version, content_sha256"):
            return None
        if self.last_sql.startswith("INSERT INTO task_dataset"):
            return (self.dataset_id,)
        raise AssertionError(f"unexpected fetchone for {self.last_sql}")


class _DatasetDatabase:
    def __init__(self) -> None:
        self.cursor_value = _DatasetCursor()

    def transaction(self) -> _Context:
        return _Context()

    def cursor(self) -> _Context:
        return _Context(self.cursor_value)


def test_register_task_dataset_persists_every_duplicate_record_without_conflict() -> None:
    database = _DatasetDatabase()
    store = TaskStore.__new__(TaskStore)
    store.database = database  # type: ignore[assignment]
    task_id = uuid4()

    dataset_id, version = store.register_task_dataset(
        task_id=task_id,
        logical_name="evidence_blocks",
        dataset_kind="evidence_blocks",
        schema_definition={"type": "object"},
        records=[
            {"record_key": "B01", "record": {"text": "first"}},
            {"record_key": "B01", "record": {"text": "second"}},
        ],
        source_artifact_ids=[],
        data_artifact_id=uuid4(),
        content_sha256="a" * 64,
        quality_summary={"duplicate_record_key_count": 1},
    )

    assert dataset_id == database.cursor_value.dataset_id
    assert version == 1
    advisory_calls = [
        params
        for sql, params in database.cursor_value.calls
        if sql.startswith("SELECT pg_advisory_xact_lock")
    ]
    assert advisory_calls == [(f"{task_id}:evidence_blocks",)]
    record_calls = [
        params
        for sql, params in database.cursor_value.calls
        if sql.startswith("INSERT INTO task_data_record")
    ]
    assert len(record_calls) == 2
    assert record_calls[0][2] == "B01"
    assert record_calls[1][2] == "B01#duplicate-00000002"
    assert json.loads(record_calls[1][4])["record_key_collision"][
        "original_record_key"
    ] == "B01"
    dataset_insert = next(
        params
        for sql, params in database.cursor_value.calls
        if sql.startswith("INSERT INTO task_dataset")
    )
    persisted_quality = json.loads(dataset_insert[10])
    assert persisted_quality["record_key_collision_count"] == 1
    assert persisted_quality["stored_unique_record_key_count"] == 2
