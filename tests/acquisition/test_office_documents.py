from io import BytesIO
from uuid import uuid4
from zipfile import ZipFile

import pytest

from trusted_researcher.acquisition.office_documents import (
    OfficeExtractionError,
    detect_office_kind,
    extract_office_blocks,
    normalize_office_document,
    replay_office_locator,
)


def _archive(files: dict[str, str]) -> bytes:
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for name, body in files.items():
            archive.writestr(name, body)
    return buffer.getvalue()


def test_docx_is_detected_and_normalized_to_replayable_markdown() -> None:
    raw = _archive(
        {
            "word/document.xml": """<w:document xmlns:w="urn:w"><w:body>
            <w:p><w:r><w:t>Annual report</w:t></w:r></w:p>
            <w:p><w:r><w:t>Revenue was 125.</w:t></w:r></w:p>
            </w:body></w:document>""",
        }
    )
    assert detect_office_kind(raw, "application/octet-stream") == "docx"
    result = normalize_office_document(raw, "application/octet-stream")
    assert result.kind == "docx"
    assert result.item_count == 2
    assert b"Revenue was 125" in result.markdown


def test_xlsx_shared_strings_formulas_and_values_are_preserved() -> None:
    raw = _archive(
        {
            "xl/workbook.xml": "<workbook/>",
            "xl/sharedStrings.xml": """<sst xmlns="urn:x"><si><t>Revenue</t></si></sst>""",
            "xl/worksheets/sheet1.xml": """<worksheet xmlns="urn:x"><sheetData><row r="1">
            <c r="A1" t="s"><v>0</v></c><c r="B1"><f>100+25</f><v>125</v></c>
            </row></sheetData></worksheet>""",
        }
    )
    result = normalize_office_document(raw, "application/octet-stream")
    assert result.kind == "xlsx"
    assert b"Revenue" in result.markdown
    assert b"=100+25 -> 125" in result.markdown


def test_pptx_slide_order_and_text_are_preserved() -> None:
    raw = _archive(
        {
            "ppt/presentation.xml": "<presentation/>",
            "ppt/slides/slide2.xml": '<p:sld xmlns:p="urn:p" xmlns:a="urn:a"><a:p><a:r><a:t>Second</a:t></a:r></a:p></p:sld>',
            "ppt/slides/slide1.xml": '<p:sld xmlns:p="urn:p" xmlns:a="urn:a"><a:p><a:r><a:t>First</a:t></a:r></a:p></p:sld>',
        }
    )
    result = normalize_office_document(raw, "application/octet-stream")
    assert result.kind == "pptx"
    assert result.section_count == 2
    assert result.markdown.index(b"First") < result.markdown.index(b"Second")


def test_legacy_binary_office_is_explicitly_unsupported() -> None:
    with pytest.raises(OfficeExtractionError, match="not a supported OOXML"):
        normalize_office_document(
            b"\xd0\xcf\x11\xe0legacy",
            "application/msword",
        )


def test_docx_blocks_replay_against_original_ooxml_part() -> None:
    raw = _archive(
        {
            "word/document.xml": """<w:document xmlns:w="urn:w"><w:body>
            <w:p><w:r><w:t>Revenue was 125.</w:t></w:r></w:p>
            </w:body></w:document>""",
            "word/comments.xml": """<w:comments xmlns:w="urn:w"><w:comment w:id="7">
            <w:p><w:r><w:t>Auditor note</w:t></w:r></w:p></w:comment></w:comments>""",
        }
    )
    result = extract_office_blocks(
        raw, "application/octet-stream", source_id="report.docx", artifact_id=uuid4()
    )
    assert [block.text for block in result.blocks] == ["Revenue was 125.", "Auditor note"]
    assert result.blocks[0].locator.part_name == "word/document.xml"
    assert result.blocks[1].locator.item_kind == "comment"
    assert all(replay_office_locator(raw, block.locator).matched for block in result.blocks)


def test_xlsx_cells_use_replayable_cell_keys() -> None:
    raw = _archive(
        {
            "xl/workbook.xml": "<workbook/>",
            "xl/sharedStrings.xml": """<sst xmlns="urn:x"><si><t>Revenue</t></si></sst>""",
            "xl/worksheets/sheet1.xml": """<worksheet xmlns="urn:x"><sheetData><row r="1">
            <c r="A1" t="s"><v>0</v></c><c r="B1"><f>100+25</f><v>125</v></c>
            </row></sheetData></worksheet>""",
        }
    )
    result = extract_office_blocks(
        raw, "application/octet-stream", source_id="model.xlsx", artifact_id=uuid4()
    )
    assert [(block.locator.item_key, block.text) for block in result.blocks] == [
        ("A1", "Revenue"),
        ("B1", "=100+25 -> 125"),
    ]
    assert all(replay_office_locator(raw, block.locator).matched for block in result.blocks)
