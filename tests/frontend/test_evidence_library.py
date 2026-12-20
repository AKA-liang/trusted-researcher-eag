from pathlib import Path


COMPONENT = (
    Path(__file__).parents[2]
    / "frontend"
    / "src"
    / "components"
    / "EvidenceLibrary.jsx"
)


def test_evidence_library_exposes_review_and_conflict_filters() -> None:
    component = COMPONENT.read_text(encoding="utf-8")

    assert "复核状态" in component
    assert "冲突风险" in component
    assert 'reviewFilter === "needs_review"' in component
    assert "source.conflict_risk" in component


def test_evidence_library_exposes_replay_metadata() -> None:
    component = COMPONENT.read_text(encoding="utf-8")

    assert "Block ID" in component
    assert "Raw Artifact" in component
    assert "Parsed Blocks" in component
    assert "Independence Cluster" in component
    assert "span.locator" in component
