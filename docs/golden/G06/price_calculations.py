from decimal import Decimal, ROUND_HALF_UP
import json

SEATS = Decimal("20")
MONTHS = Decimal("12")
HOURS_PER_BILLING_MONTH = Decimal("730")


def money(value: Decimal) -> str:
    return str(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


plans = [
    {
        "product": "GitHub Copilot",
        "plan": "Business",
        "billing": "monthly seat price",
        "seat_month": Decimal("19"),
        "source_formula": "$19 × 20 × 12",
    },
    {
        "product": "Cursor",
        "plan": "Teams Standard",
        "billing": "annual commitment",
        "seat_month": Decimal("32"),
        "source_formula": "$32 × 20 × 12",
    },
    {
        "product": "OpenAI Codex",
        "plan": "ChatGPT Business",
        "billing": "annual commitment",
        "seat_month": Decimal("20"),
        "source_formula": "$20 × 20 × 12",
    },
    {
        "product": "Claude Code",
        "plan": "Claude Team Standard",
        "billing": "annual commitment",
        "seat_month": Decimal("20"),
        "source_formula": "$20 × 20 × 12",
    },
    {
        "product": "Gemini Code Assist",
        "plan": "Standard",
        "billing": "12-month commitment; hourly list rate billed monthly",
        "seat_month": Decimal("0.026027397") * HOURS_PER_BILLING_MONTH,
        "source_formula": "$0.026027397 × 730 × 20 × 12",
    },
]

alternatives = [
    ("Cursor", "Teams Standard month-to-month", Decimal("40")),
    ("OpenAI Codex", "ChatGPT Business monthly", Decimal("25")),
    ("Claude Code", "Claude Team Standard monthly", Decimal("25")),
    ("Gemini Code Assist", "Standard monthly commitment", Decimal("0.031232877") * HOURS_PER_BILLING_MONTH),
    ("GitHub Copilot", "Enterprise", Decimal("39")),
    ("Cursor", "Teams Premium annual", Decimal("96")),
    ("Claude Code", "Claude Team Premium annual", Decimal("100")),
    ("Gemini Code Assist", "Enterprise 12-month commitment", Decimal("0.061643836") * HOURS_PER_BILLING_MONTH),
]

result = {
    "assumptions": {
        "seats": int(SEATS),
        "months": int(MONTHS),
        "currency": "USD",
        "taxes": "excluded",
        "usage_overages": "excluded",
        "google_billing_hours_per_month": int(HOURS_PER_BILLING_MONTH),
    },
    "baseline": [],
    "alternatives": [],
}

for plan in plans:
    annual = plan["seat_month"] * SEATS * MONTHS
    result["baseline"].append({
        "product": plan["product"],
        "plan": plan["plan"],
        "billing": plan["billing"],
        "seat_month_usd": money(plan["seat_month"]),
        "annual_20_seat_base_usd": money(annual),
        "formula": plan["source_formula"],
    })

for product, plan, seat_month in alternatives:
    result["alternatives"].append({
        "product": product,
        "plan": plan,
        "seat_month_usd": money(seat_month),
        "annual_20_seat_base_usd": money(seat_month * SEATS * MONTHS),
    })

expected = {
    "GitHub Copilot": "4560.00",
    "Cursor": "7680.00",
    "OpenAI Codex": "4800.00",
    "Claude Code": "4800.00",
    "Gemini Code Assist": "4560.00",
}
for row in result["baseline"]:
    assert row["annual_20_seat_base_usd"] == expected[row["product"]]

print(json.dumps(result, ensure_ascii=False, indent=2))
