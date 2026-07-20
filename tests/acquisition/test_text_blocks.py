from pathlib import Path
from uuid import uuid4

from trusted_researcher.acquisition.text_blocks import parse_text_blocks, replay_text_locator


FIXTURE = Path(__file__).parents[1] / "fixtures" / "html" / "article.md"


def test_markdown_blocks_are_granular_and_replayable() -> None:
    raw = FIXTURE.read_bytes()
    artifact_id = uuid4()
    blocks = parse_text_blocks(raw, source_id="fixture-markdown", artifact_id=artifact_id)
    assert len(blocks) >= 7
    assert all(replay_text_locator(raw, block.locator).matched for block in blocks)
    assert any(block.block_type.value == "heading" for block in blocks)
    assert any(block.block_type.value == "table_row" for block in blocks)


def test_text_locator_is_bound_to_artifact_hash() -> None:
    raw = FIXTURE.read_bytes()
    block = parse_text_blocks(raw, source_id="fixture-markdown", artifact_id=uuid4())[0]
    result = replay_text_locator(raw + b"\nchanged", block.locator)
    assert not result.matched
    assert result.reason == "artifact_hash_mismatch"
