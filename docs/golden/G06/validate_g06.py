import json
from decimal import Decimal
from pathlib import Path


BASE = Path(__file__).resolve().parent


def load_json(name: str):
    with (BASE / name).open(encoding="utf-8") as handle:
        return json.load(handle)


def load_jsonl(name: str):
    rows = []
    with (BASE / name).open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if line.strip():
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError as exc:
                    raise AssertionError(f"{name}:{line_number}: {exc}") from exc
    return rows


registry = load_json("source_registry.json")
matrix = load_json("product_matrix.json")
artifact = load_json("artifact.json")
claims = load_jsonl("claims.jsonl")
conflicts = load_jsonl("conflicts.jsonl")

source_ids = {source["id"] for source in registry["sources"]}
assert len(source_ids) == len(registry["sources"])
assert len(source_ids) == 21

expected_products = {
    "GitHub Copilot",
    "Cursor",
    "OpenAI Codex",
    "Claude Code",
    "Gemini Code Assist",
}
assert {row["product"] for row in matrix["products"]} == expected_products

for product in matrix["products"]:
    assert set(product["source_ids"]).issubset(source_ids)

for claim in claims:
    assert claim["last_verified"] == "2026-07-20"
    for evidence in claim.get("evidence", []):
        assert evidence["source_id"] in source_ids
    for evidence in claim.get("counterevidence", []):
        assert evidence["source_id"] in source_ids

for conflict in conflicts:
    for field, value in conflict.items():
        if field.startswith("evidence_") and isinstance(value, dict):
            assert value["source_id"] in source_ids

expected_costs = {
    "GitHub Copilot": Decimal("4560"),
    "Cursor": Decimal("7680"),
    "OpenAI Codex": Decimal("4800"),
    "Claude Code": Decimal("4800"),
    "Gemini Code Assist": Decimal("4560"),
}
for product in matrix["products"]:
    assert Decimal(str(product["annual_20_seat_base"])) == expected_costs[product["product"]]

cost_rows = artifact["snapshot"]["datasets"]["costs"]
assert {row["product"] for row in cost_rows} == expected_products
for row in cost_rows:
    assert Decimal(str(row["annual_20"])) == expected_costs[row["product"]]

manifest = artifact["manifest"]
assert len(manifest["charts"]) == 1
assert len(manifest["tables"]) == 8
assert len(manifest["cards"]) == 4
assert any(block["type"] == "chart" for block in manifest["blocks"])

artifact_source_ids = {source["id"] for source in manifest["sources"]}
for card in manifest["cards"]:
    assert card["sourceId"] in artifact_source_ids
for chart in manifest["charts"]:
    assert chart["sourceId"] in artifact_source_ids
for table in manifest["tables"]:
    assert table["sourceId"] in artifact_source_ids

report = BASE / "report.html"
assert report.exists() and report.stat().st_size > 100_000
report_text = report.read_text(encoding="utf-8")
for required in [
    "AI编程产品选型",
    "20席12个月公开基础订阅费",
    "Recommended next steps",
    "Further questions",
    "30天试点计分卡",
]:
    assert required in report_text

print(
    "PASS: 5 products, 21 sources, "
    f"{len(claims)} claims, {len(conflicts)} conflicts, "
    "1 chart, 8 tables, 4 cards, and portable HTML checks passed."
)
