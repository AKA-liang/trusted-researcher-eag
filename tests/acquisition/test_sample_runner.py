import asyncio
from pathlib import Path

from trusted_researcher.acquisition.sample_runner import _allowed_domain, run_samples


ROOT = Path(__file__).parents[2]
MANIFEST = ROOT / "evals" / "acquisition" / "page_samples_v0.1.json"


def test_runner_scores_local_locators_and_rejected_urls_without_network() -> None:
    result = asyncio.run(
        run_samples(
            MANIFEST,
            sample_ids={"LOCAL-01", "LOCAL-03", "SEC-01", "SEC-08"},
            root=ROOT,
        )
    )
    details = {item["sample_id"]: item for item in result["details"]}
    assert details["LOCAL-01"]["locator_replay_passed"] == details["LOCAL-01"]["locator_replay_total"]
    assert details["LOCAL-03"]["block_count"] > 0
    assert details["SEC-01"]["result"] == "rejected"
    assert details["SEC-08"]["result"] == "rejected"
    assert result["metrics"]["search_snippet_evidence_count"] == 0


def test_evaluation_allowlist_accepts_same_registered_site_redirects() -> None:
    assert _allowed_domain("https://docs.cursor.com/account/pricing") == "cursor.com"
    assert _allowed_domain("https://www.cursor.com/security") == "cursor.com"
    assert _allowed_domain("https://cloud.google.com/products/gemini/pricing") == "google.com"
