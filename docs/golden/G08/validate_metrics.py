import json
import math
from pathlib import Path


ROOT = Path(__file__).resolve().parent
DATA = json.loads((ROOT / "quarterly_metrics.json").read_text(encoding="utf-8"))


def close(actual, expected, tolerance, label):
    if not math.isclose(actual, expected, abs_tol=tolerance):
        raise AssertionError(f"{label}: actual={actual}, expected={expected}, tolerance={tolerance}")


for row in DATA["periods"]:
    period = row["period"]
    f = row["financials"]
    s = row["segments"]
    phone = row["smartphone"]
    ev = row["ev"]
    rec = row["non_ifrs_reconciliation"]

    close(s["smartphone_aiot_revenue"] + s["ev_ai_new_revenue"], f["revenue"], 0.2, f"{period} segment sum")
    # Shipments are disclosed to 0.1m and ASP to RMB0.1, so a small residual is expected.
    close(phone["shipments_million"] * phone["asp_rmb"], phone["revenue"], 60.0, f"{period} smartphone volume-price identity")
    close(ev["deliveries"] * ev["asp_rmb"] / 1_000_000, ev["pure_ev_revenue"], 70.0, f"{period} EV delivery-ASP identity")
    adjustment_sum = sum(v for k, v in rec.items() if k not in {"ifrs_profit", "adjusted_net_profit"})
    close(rec["ifrs_profit"] + adjustment_sum, rec["adjusted_net_profit"], 0.002, f"{period} non-IFRS reconciliation")


q1 = next(row for row in DATA["periods"] if row["period"] == "2026Q1")
association_total = sum(x["value"] for x in DATA["independent_checks"]["2026Q1_ev_monthly_sales"])
close(association_total, q1["ev"]["deliveries"], 0, "2026Q1 association EV sales vs company deliveries")

phone_check = DATA["independent_checks"]["2026Q1_smartphone"]
close(phone_check["company_shipments_million"], phone_check["idc_shipments_million"], 0.1, "2026Q1 IDC smartphone shipments")
close(phone_check["company_yoy_pct"], phone_check["idc_yoy_pct"], 0.2, "2026Q1 IDC smartphone YoY")


bridges = {}
for row in DATA["periods"]:
    f = row["financials"]
    s = row["segments"]
    total_prior = s["smartphone_aiot_prior_year_revenue"] + s["ev_ai_new_prior_year_revenue"]
    total_delta = f["revenue"] - total_prior
    phone_delta = s["smartphone_aiot_revenue"] - s["smartphone_aiot_prior_year_revenue"]
    ev_delta = s["ev_ai_new_revenue"] - s["ev_ai_new_prior_year_revenue"]
    close(phone_delta + ev_delta, total_delta, 0.2, f"{row['period']} segment growth bridge")
    bridges[row["period"]] = {
        "total_revenue_change": round(total_delta, 1),
        "smartphone_aiot_change": round(phone_delta, 1),
        "ev_ai_new_change": round(ev_delta, 1),
        "ev_share_of_net_change_pct": None if abs(total_delta) < 0.1 else round(ev_delta / total_delta * 100, 1),
    }

print(json.dumps({"status": "PASS", "periods_checked": 4, "growth_bridges": bridges}, ensure_ascii=False, indent=2))
