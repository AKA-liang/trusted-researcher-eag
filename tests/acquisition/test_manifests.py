import json
from pathlib import Path

import pytest

from trusted_researcher.acquisition.bakeoff import load_manifest, score_sources
from trusted_researcher.acquisition.evaluation import load_page_sample_manifest
from trusted_researcher.acquisition.security import URLSecurityError, validate_url_syntax


ROOT = Path(__file__).parents[2]
EVALS = ROOT / "evals" / "acquisition"


@pytest.mark.parametrize(
    "name",
    ["provider_bakeoff_g01.json", "provider_bakeoff_g06.json", "provider_bakeoff_g06_v0.2.json"],
)
def test_bakeoff_manifests_are_valid(name: str) -> None:
    manifest = load_manifest(EVALS / name)
    assert manifest.queries
    assert manifest.sources


def test_alias_urls_count_as_one_gold_source() -> None:
    score = score_sources(
        ["https://www.cursor.com/pricing"],
        {"CURSOR": {"https://cursor.com/pricing", "https://www.cursor.com/pricing"}},
        10,
    )
    assert score["gold_count"] == 1
    assert score["hit_count"] == 1
    assert score["recall"] == 1.0


def test_page_sample_manifest_is_frozen_at_fifty_unique_cases() -> None:
    payload = json.loads((EVALS / "page_samples_v0.1.json").read_text(encoding="utf-8"))
    samples = payload["samples"]
    assert payload["sample_count"] == 50
    assert len(samples) == 50
    assert len({sample["id"] for sample in samples}) == 50
    assert {sample["cohort"] for sample in samples} >= {"G01", "G06", "locator", "security"}


def test_cursor_dynamic_regression_manifest_is_frozen() -> None:
    manifest = load_page_sample_manifest(EVALS / "cursor_dynamic_regressions_v0.1.json")
    assert manifest.sample_count == 4
    assert all(sample.kind == "dynamic_html" for sample in manifest.samples)


def test_dynamic_v02_manifest_has_eleven_current_samples() -> None:
    manifest = load_page_sample_manifest(EVALS / "dynamic_pages_v0.2.json")
    assert manifest.sample_count == 11
    assert {sample.cohort for sample in manifest.samples} == {"G01", "G06"}
    assert all(sample.kind == "dynamic_html" for sample in manifest.samples)


def test_static_v02_manifest_has_twenty_four_current_samples() -> None:
    manifest = load_page_sample_manifest(EVALS / "static_pages_v0.2.json")
    assert manifest.sample_count == 24
    assert {sample.cohort for sample in manifest.samples} == {"G01", "G06"}
    assert all(sample.kind == "static_html" for sample in manifest.samples)


def test_all_rejected_url_samples_are_rejected() -> None:
    payload = json.loads((EVALS / "page_samples_v0.1.json").read_text(encoding="utf-8"))
    rejected = [sample["target"] for sample in payload["samples"] if sample["kind"] == "rejected_url"]
    assert len(rejected) == 8
    for url in rejected:
        with pytest.raises(URLSecurityError):
            validate_url_syntax(url)
