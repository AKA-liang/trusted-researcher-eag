from pathlib import Path
from uuid import UUID

import pytest

from trusted_researcher.acquisition.http_fetcher import domain_is_allowed
from trusted_researcher.environment import load_env_file
from trusted_researcher.pilot import evaluate_dimension_coverage, source_document_family
from trusted_researcher.task_store import artifact_object_key


def test_artifact_key_is_task_scoped_and_sanitized() -> None:
    task_id = UUID("00000000-0000-0000-0000-000000000001")
    artifact_id = UUID("00000000-0000-0000-0000-000000000002")
    assert artifact_object_key(task_id, artifact_id, "raw page?.html") == (
        "tasks/00000000-0000-0000-0000-000000000001/artifacts/"
        "00000000-0000-0000-0000-000000000002/raw-page-.html"
    )


@pytest.mark.parametrize(
    "host,expected",
    [
        ("cursor.com", True),
        ("www.cursor.com", True),
        ("docs.cursor.com", True),
        ("cursor.com.attacker.test", False),
        ("notcursor.com", False),
    ],
)
def test_domain_allowlist_uses_label_boundaries(host: str, expected: bool) -> None:
    assert domain_is_allowed(host, {"cursor.com"}) is expected


def test_dimension_coverage_only_reports_presence() -> None:
    coverage = evaluate_dimension_coverage(
        [{"id": "B1", "source_url": "https://cursor.com/pricing", "text": "Teams costs $32 per user / mo."}],
        ["current_price", "privacy_mode_training_commitment"],
    )
    assert coverage["current_price"]["present"]
    assert not coverage["privacy_mode_training_commitment"]["present"]


def test_document_family() -> None:
    assert source_document_family("https://cursor.com/help/account-and-billing/pricing") == "pricing"
    assert source_document_family("https://cursor.com/security") == "security"


def test_dotenv_loader_rejects_invalid_line(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text("NOT VALID\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_env_file(path)
