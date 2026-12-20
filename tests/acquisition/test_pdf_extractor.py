from io import BytesIO
from uuid import uuid4

import pytest
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from trusted_researcher.acquisition.contracts import PDFLocator
from trusted_researcher.acquisition.pdf_extractor import (
    PDFExtractionError,
    extract_pdf_blocks,
    parse_tesseract_tsv,
    render_pdf_page,
    replay_pdf_locator,
    select_pdf_locator_replay_sample,
)
from trusted_researcher.acquisition.replay import replay_block


def _native_pdf() -> bytes:
    buffer = BytesIO()
    document = SimpleDocTemplate(buffer, pagesize=letter)
    styles = getSampleStyleSheet()
    table = Table(
        [["Metric", "2024", "2025"], ["Revenue", "100", "125"], ["Units", "40", "63"]],
        colWidths=[150, 90, 90],
    )
    table.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.75, colors.black),
                ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
            ]
        )
    )
    document.build(
        [
            Paragraph("Verified public annual report", styles["Title"]),
            Paragraph(
                "This paragraph contains enough native text to keep the page on the deterministic native extraction path.",
                styles["BodyText"],
            ),
            Spacer(1, 12),
            table,
        ]
    )
    return buffer.getvalue()


def test_native_pdf_text_tables_and_every_locator_replay() -> None:
    raw = _native_pdf()
    result = extract_pdf_blocks(
        raw,
        source_id="https://example.com/report.pdf",
        artifact_id=uuid4(),
        enable_ocr=False,
    )
    assert result.evidence_usable
    assert result.page_count == 1
    assert result.native_page_count == 1
    assert result.table_row_count >= 3
    assert any(block.block_type.value == "table_row" for block in result.blocks)
    for block in result.blocks:
        assert isinstance(block.locator, PDFLocator)
        assert replay_pdf_locator(raw, block.locator).matched
        assert replay_block(raw, block.model_dump(mode="json"))["matched"]


def test_render_pdf_page_produces_a_real_png() -> None:
    png = render_pdf_page(_native_pdf(), 1, dpi=96)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(png) > 1_000


def test_parse_tesseract_tsv_groups_words_into_replayable_lines() -> None:
    tsv = """level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext
5\t1\t1\t1\t1\t1\t10\t20\t30\t12\t95.1\tHello
5\t1\t1\t1\t1\t2\t45\t20\t35\t12\t93.2\tworld
5\t1\t1\t1\t2\t1\t10\t45\t25\t12\t90.0\tSecond
5\t1\t1\t1\t2\t2\t40\t45\t20\t12\t91.0\tline
"""
    items = parse_tesseract_tsv(tsv, engine_version="tesseract 5", language="eng")
    assert [item.text for item in items] == ["Hello world", "Second line"]
    assert items[0].bbox == (10.0, 20.0, 80.0, 32.0)
    assert items[0].coordinate_space == "render_pixels"


def test_non_pdf_is_rejected_before_parser_work() -> None:
    with pytest.raises(PDFExtractionError) as captured:
        extract_pdf_blocks(b"<html>not a pdf</html>", source_id="x", artifact_id=uuid4())
    assert captured.value.code == "not_pdf"


def test_long_pdf_locator_replay_sample_is_bounded_and_spans_document() -> None:
    result = extract_pdf_blocks(
        _native_pdf(),
        source_id="https://official.example/long.pdf",
        artifact_id=uuid4(),
        enable_ocr=False,
    )
    template = result.blocks[0]
    blocks = [
        template.model_copy(
            update={
                "locator": template.locator.model_copy(update={"page_number": page_number})
            }
        )
        for page_number in range(1, 81)
    ]

    sample = select_pdf_locator_replay_sample(blocks, maximum=16)

    assert len(sample) == 16
    assert sample[0].locator.page_number == 1
    assert sample[-1].locator.page_number == 80
    assert len({block.locator.page_number for block in sample}) == 16
