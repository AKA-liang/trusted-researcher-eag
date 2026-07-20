from pathlib import Path
from uuid import uuid4

from trusted_researcher.acquisition.html_blocks import parse_html_blocks
from trusted_researcher.acquisition.replay import replay_block
from trusted_researcher.acquisition.text_blocks import parse_text_blocks


FIXTURES = Path(__file__).parents[1] / "fixtures" / "html"


def test_generic_replay_supports_html_and_text_locators() -> None:
    html = (FIXTURES / "article_v1.html").read_bytes()
    markdown = (FIXTURES / "article.md").read_bytes()
    html_block = parse_html_blocks(html, source_id="html", artifact_id=uuid4())[0]
    text_block = parse_text_blocks(markdown, source_id="text", artifact_id=uuid4())[0]
    assert replay_block(html, html_block.model_dump(mode="json"))["matched"]
    assert replay_block(markdown, text_block.model_dump(mode="json"))["matched"]
