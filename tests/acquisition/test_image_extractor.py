from io import BytesIO
from uuid import uuid4

import httpx
from PIL import Image, ImageDraw
import pytest

from trusted_researcher.acquisition.image_dedup import compare_images
from trusted_researcher.acquisition.image_extractor import (
    GoogleCloudVisionClient,
    extract_image_blocks,
    image_fingerprint,
    replay_image_locator,
)


TSV = """level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext
5\t1\t1\t1\t1\t1\t10\t20\t60\t20\t96\tAnnual
5\t1\t1\t1\t1\t2\t75\t20\t50\t20\t95\treport
5\t1\t1\t1\t2\t1\t10\t50\t70\t20\t94\tRevenue
5\t1\t1\t1\t2\t2\t85\t50\t30\t20\t93\t125
"""


def _png(*, changed: bool = False) -> bytes:
    image = Image.new("RGB", (180, 100), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((10, 20, 125, 70), outline="black", width=2)
    if changed:
        draw.rectangle((150, 80, 160, 90), fill="red")
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def test_image_ocr_blocks_have_pixel_locators_and_replay() -> None:
    raw = _png()
    result = extract_image_blocks(
        raw, source_id="chart.png", artifact_id=uuid4(), tsv=TSV, executable="missing"
    )
    assert [block.text for block in result.blocks] == ["Annual report", "Revenue 125"]
    assert result.blocks[0].locator.bbox == (10, 20, 125, 40)
    assert replay_image_locator(raw, result.blocks[1].locator, tsv=TSV, executable="missing").matched


def test_semantic_dedup_combines_perceptual_and_ocr_similarity() -> None:
    left = image_fingerprint(_png())
    right = image_fingerprint(_png(changed=True))
    decision = compare_images(
        left,
        right,
        left_ocr="Revenue increased to 125 million",
        right_ocr="Revenue increased to 125 million",
        left_labels=("financial chart",),
        right_labels=("financial chart",),
    )
    assert decision.ocr_jaccard == 1.0
    assert decision.duplicate


@pytest.mark.asyncio
async def test_google_vision_web_detection_normalizes_reverse_matches() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["key"] == "vision-key"
        return httpx.Response(
            200,
            json={
                "responses": [
                    {
                        "fullTextAnnotation": {"text": "Revenue 125"},
                        "labelAnnotations": [{"description": "Chart"}],
                        "logoAnnotations": [{"description": "Example"}],
                        "webDetection": {
                            "webEntities": [{"description": "Annual report"}],
                            "bestGuessLabels": [{"label": "financial report"}],
                            "pagesWithMatchingImages": [{"url": "https://example.com/report", "score": 0.9}],
                            "visuallySimilarImages": [{"url": "https://cdn.example.com/similar.png"}],
                        },
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        analysis = await GoogleCloudVisionClient(client, "vision-key").analyze(_png())
    assert analysis.full_text == "Revenue 125"
    assert analysis.labels == ("Chart",)
    assert [(match.match_type, match.url) for match in analysis.web_matches] == [
        ("page", "https://example.com/report"),
        ("similar", "https://cdn.example.com/similar.png"),
    ]
