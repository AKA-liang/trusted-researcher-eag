from uuid import uuid4

from trusted_researcher.acquisition.text_blocks import (
    parse_text_blocks,
    replay_text_locator,
)
from trusted_researcher.acquisition.text_decoding import decode_text_bytes


def test_declared_japanese_encoding_is_lossless_and_replayable() -> None:
    body = "決算短信と有価証券報告書".encode("shift_jis")
    decoded = decode_text_bytes(
        body,
        content_type="text/plain; charset=shift_jis",
    )
    assert decoded.text == "決算短信と有価証券報告書"
    assert decoded.decision_source == "content_type_charset"
    assert decoded.lossless
    blocks = parse_text_blocks(
        body,
        source_id="jp-fixture",
        artifact_id=uuid4(),
        content_type="text/plain; charset=shift_jis",
    )
    assert blocks[0].normalized_text == decoded.text
    assert blocks[0].locator.encoding == "shift_jis"
    assert replay_text_locator(body, blocks[0].locator).matched


def test_utf16_bom_takes_precedence() -> None:
    body = "공시 원문".encode("utf-16")
    decoded = decode_text_bytes(body, content_type="text/plain")
    assert decoded.text == "공시 원문"
    assert decoded.decision_source == "byte_order_mark"
