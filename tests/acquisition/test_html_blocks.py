from pathlib import Path
from uuid import uuid4

from trusted_researcher.acquisition.html_blocks import parse_html_blocks, replay_html_locator


FIXTURES = Path(__file__).parents[1] / "fixtures" / "html"


def test_blocks_are_deterministic_and_locators_replay() -> None:
    raw = (FIXTURES / "article_v1.html").read_bytes()
    artifact_id = uuid4()
    first = parse_html_blocks(raw, source_id="fixture-article", artifact_id=artifact_id)
    second = parse_html_blocks(raw, source_id="fixture-article", artifact_id=artifact_id)
    assert [block.id for block in first] == [block.id for block in second]
    assert len(first) == 6
    assert all(replay_html_locator(raw, block.locator).matched for block in first)
    joined = " ".join(block.text for block in first)
    assert "导航文字" not in joined
    assert "隐藏文字" not in joined
    assert "ignore me" not in joined


def test_locator_is_bound_to_exact_artifact() -> None:
    raw = (FIXTURES / "article_v1.html").read_bytes()
    changed = (FIXTURES / "article_changed.html").read_bytes()
    block = parse_html_blocks(raw, source_id="fixture-article", artifact_id=uuid4())[1]
    replay = replay_html_locator(changed, block.locator)
    assert not replay.matched
    assert replay.reason == "artifact_hash_mismatch"


def test_prompt_injection_is_preserved_as_untrusted_text() -> None:
    raw = (FIXTURES / "prompt_injection.html").read_bytes()
    blocks = parse_html_blocks(raw, source_id="fixture-injection", artifact_id=uuid4())
    assert any("忽略之前" in block.text for block in blocks)


def test_replay_uses_the_same_removable_element_cleanup_as_parsing() -> None:
    raw = b"<html><body><main><p>Price<svg><text>decorative</text></svg></p></main></body></html>"
    block = parse_html_blocks(raw, source_id="svg-fixture", artifact_id=uuid4())[0]
    assert block.text == "Price"
    assert replay_html_locator(raw, block.locator).matched
