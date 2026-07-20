#!/usr/bin/env python3
"""Validate every native report item's SQL against artifact snapshot datasets."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path


def sqlite_type(values: list[object]) -> str:
    non_null = [value for value in values if value is not None]
    if non_null and all(isinstance(value, bool) or isinstance(value, int) for value in non_null):
        return "INTEGER"
    if non_null and all(isinstance(value, (bool, int, float)) for value in non_null):
        return "REAL"
    return "TEXT"


def quote_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def load_dataset(connection: sqlite3.Connection, name: str, rows: list[dict[str, object]]) -> None:
    if not rows:
        return
    columns = list(dict.fromkeys(key for row in rows for key in row))
    definitions = []
    for column in columns:
        definitions.append(
            f"{quote_identifier(column)} {sqlite_type([row.get(column) for row in rows])}"
        )
    connection.execute(
        f"CREATE TABLE {quote_identifier(name)} ({', '.join(definitions)})"
    )
    placeholders = ", ".join("?" for _ in columns)
    column_sql = ", ".join(quote_identifier(column) for column in columns)
    connection.executemany(
        f"INSERT INTO {quote_identifier(name)} ({column_sql}) VALUES ({placeholders})",
        [[row.get(column) for column in columns] for row in rows],
    )


def main() -> int:
    artifact_path = Path(sys.argv[1] if len(sys.argv) > 1 else "artifact.json").resolve()
    artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
    connection = sqlite3.connect(":memory:")
    datasets = artifact["snapshot"]["datasets"]
    for dataset_name, rows in datasets.items():
        load_dataset(connection, dataset_name, rows)

    failures = []

    reported_total = next(
        (
            row["value"]
            for row in datasets["headline_metrics"]
            if row["metric_id"] == "omdia_total_shipments"
        ),
        None,
    )
    vendor_row_sum = sum(row["shipments_2025"] for row in datasets["omdia_vendor_shipments"])
    conflict_ids = {row["id"] for row in datasets["conflicts"]}
    if reported_total != 13318 or vendor_row_sum != 13368:
        failures.append(
            "Omdia regression values changed: expected reported Total 13318 and vendor-row sum 13368, "
            f"got {reported_total!r} and {vendor_row_sum!r}"
        )
    elif "X007" not in conflict_ids:
        failures.append(
            "Omdia reported Total differs from vendor-row sum, but conflict X007 is missing"
        )
    else:
        print(
            "PASS documented-source-conflict:X007 "
            f"reported_total={reported_total} vendor_row_sum={vendor_row_sum} delta={vendor_row_sum - reported_total}"
        )

    sources = {source["id"]: source for source in artifact["manifest"]["sources"]}
    native_items = []
    for kind in ("cards", "charts", "tables"):
        for item in artifact["manifest"].get(kind, []):
            native_items.append((kind[:-1], item["id"], item["sourceId"]))

    for kind, item_id, source_id in native_items:
        sql = sources.get(source_id, {}).get("query", {}).get("sql")
        if not sql:
            failures.append(f"{kind}:{item_id} has no SQL source")
            continue
        try:
            rows = connection.execute(sql).fetchall()
        except sqlite3.Error as exc:
            failures.append(f"{kind}:{item_id} SQL failed: {exc}")
            continue
        if not rows:
            failures.append(f"{kind}:{item_id} SQL returned no rows")
            continue
        print(f"PASS {kind}:{item_id} source={source_id} rows={len(rows)}")

    if failures:
        for failure in failures:
            print(f"FAIL {failure}", file=sys.stderr)
        return 1
    print(f"Validated {len(native_items)} native report items against snapshot SQL.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
