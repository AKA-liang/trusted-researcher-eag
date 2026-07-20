from uuid import UUID

from trusted_researcher.acquisition.html_blocks import parse_html_blocks
from trusted_researcher.navigation.contracts import (
    ResearchNavigationSpec,
    TopicSpec,
    VersionPair,
)
from trusted_researcher.navigation.navigator import build_navigation_report


TASK_ID = UUID("00000000-0000-0000-0000-000000000001")
ARTIFACT_1 = UUID("00000000-0000-0000-0000-000000000011")
ARTIFACT_2 = UUID("00000000-0000-0000-0000-000000000012")


def _blocks(body: bytes, url: str, artifact_id: UUID) -> list[dict]:
    return [
        {**block.model_dump(mode="json"), "source_url": url}
        for block in parse_html_blocks(body, source_id=url, artifact_id=artifact_id)
    ]


def test_navigation_finds_blocks_links_and_version_changes() -> None:
    older_url = "https://subject.example.org/security"
    newer_url = "https://subject.example.org/en/security"
    older = b"""
      <main><h1>Security</h1><p>Privacy Mode prevents training.</p>
      <a href="https://provider.example.com/data-policy">Provider policy</a></main>
    """
    newer = b"""
      <main><h1>Security</h1><p>Privacy Mode prevents training and supports ZDR controls.</p>
      <a href="/reports/soc2.pdf">SOC 2 report</a></main>
    """
    spec = ResearchNavigationSpec(
        id="nav-test",
        task_id=TASK_ID,
        as_of="2026-07-20",
        seed_urls=[older_url, newer_url],
        subject_domains={"example.org"},
        upstream_domains={"example.com"},
        topics=[TopicSpec(id="privacy", label="Privacy", terms=["Privacy Mode", "ZDR"])],
        version_pairs=[VersionPair(id="security", older_url=older_url, newer_url=newer_url)],
        max_matches_per_topic=5,
        max_selected_blocks=5,
    )
    raw = {ARTIFACT_1: older, ARTIFACT_2: newer}
    report = build_navigation_report(
        spec,
        [_blocks(older, older_url, ARTIFACT_1), _blocks(newer, newer_url, ARTIFACT_2)],
        [
            {
                "final_url": older_url,
                "raw_artifact_id": str(ARTIFACT_1),
                "content_type": "text/html",
            },
            {
                "final_url": newer_url,
                "raw_artifact_id": str(ARTIFACT_2),
                "content_type": "text/html",
            },
        ],
        lambda artifact_id: raw[artifact_id],
    )
    assert report["passed"]
    assert report["topic_coverage_count"] == 1
    assert report["selected_block_count"] >= 1
    assert report["version_comparisons"][0]["status"] == "compared"
    assert report["version_comparisons"][0]["jaccard_block_similarity"] < 1
    assert any(item["relation"] == "upstream_primary" for item in report["followup_leads"])
    pdf = next(item for item in report["followup_leads"] if item["resource_type"] == "pdf")
    assert pdf["recommended_route"] == "pdf_extract_and_render"
    assert pdf["link_text_is_evidence"] is False
