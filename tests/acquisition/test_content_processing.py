from uuid import uuid4

from trusted_researcher.acquisition.content_processing import process_content_blocks
from trusted_researcher.acquisition.text_blocks import parse_text_blocks


def test_processing_manifest_exposes_every_evidence_stage() -> None:
    raw = (
        "# 공시\n\nSK hynix는 공시를 게시했다.\n\n"
        + "긴 본문입니다. " * 300
    ).encode()
    blocks = parse_text_blocks(raw, source_id="fixture", artifact_id=uuid4())
    result = process_content_blocks(
        blocks,
        target_language="zh-CN",
        declared_languages=["ko"],
        raw_original_preserved=True,
        locator_replay_accepted=True,
        maximum_chunk_characters=300,
        chunk_overlap_characters=30,
    )
    assert result.evidence_ready
    assert result.selective_translation_required
    assert len(result.chunks) > len(blocks)
    assert result.content_fingerprint is not None
    assert {stage.name for stage in result.stages} >= {
        "structure_extraction",
        "language_profiling",
        "locator_replay",
        "evidence_chunking",
        "corpus_deduplication",
        "language_aware_lexical_index",
    }
    assert all(chunk.block_text_end > chunk.block_text_start for chunk in result.chunks)


def test_locator_failure_blocks_evidence_use() -> None:
    blocks = parse_text_blocks(b"plain evidence", source_id="fixture", artifact_id=uuid4())
    result = process_content_blocks(
        blocks,
        target_language="en",
        raw_original_preserved=True,
        locator_replay_accepted=False,
    )
    assert not result.evidence_ready
    assert result.evidence_blockers == ["locator_replay_not_accepted"]
