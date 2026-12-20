"""Container smoke test for executable document-processing dependencies."""

from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
import tempfile
from uuid import uuid4

import py7zr

from trusted_researcher.acquisition.archive_extractor import extract_archive
from trusted_researcher.acquisition.email_documents import normalize_email_document
from trusted_researcher.acquisition.legacy_office import (
    OLE_SIGNATURE,
    convert_legacy_office,
)
from trusted_researcher.acquisition.office_documents import extract_office_blocks
from trusted_researcher.acquisition.ocr_languages import installed_tesseract_languages


def _version(command: list[str]) -> str:
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    return (result.stdout or result.stderr).splitlines()[0]


def main() -> None:
    result: dict[str, object] = {
        "ffmpeg": _version(["ffmpeg", "-version"]),
        "ffprobe": _version(["ffprobe", "-version"]),
        "libreoffice": _version(["soffice", "--version"]),
        "ocr_languages": list(installed_tesseract_languages("/usr/bin/tesseract")),
    }
    target = io.BytesIO()
    with py7zr.SevenZipFile(target, "w") as archive:
        archive.writestr("multilingual evidence".encode(), "evidence/notice.txt")
    expanded = extract_archive(
        target.getvalue(),
        filename="fixture.7z",
        content_type="application/x-7z-compressed",
    )
    result["seven_zip"] = {
        "member_count": len(expanded.members),
        "text": expanded.members[0].body.decode(),
    }

    eml = (
        b"From: source@example.com\r\n"
        b"To: reader@example.com\r\n"
        b"Subject: Evidence\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        b"Verified email body.\r\n"
    )
    email = normalize_email_document(
        eml,
        "message/rfc822",
        filename="fixture.eml",
    )
    result["email"] = {
        "kind": email.kind,
        "message_count": email.message_count,
        "body_found": "Verified email body." in email.markdown.decode(),
    }

    with tempfile.TemporaryDirectory(prefix="eag-stack-") as directory:
        root = Path(directory)
        text_source = root / "legacy-source.txt"
        text_source.write_text(
            "Legacy evidence\nRevenue 2026: 120.\n",
            encoding="utf-8",
        )
        modern_fixture = root / "modern"
        modern_fixture.mkdir()
        first = subprocess.run(
            [
                "soffice",
                "--headless",
                "--convert-to",
                "docx",
                "--outdir",
                str(modern_fixture),
                str(text_source),
            ],
            capture_output=True,
            check=False,
        )
        docx_path = modern_fixture / "legacy-source.docx"
        if first.returncode or not docx_path.is_file():
            raise RuntimeError((first.stderr or first.stdout).decode(errors="replace"))
        converted = root / "generated"
        converted.mkdir()
        command = [
            "soffice",
            "--headless",
            "--nologo",
            "--nodefault",
            "--nolockcheck",
            "--convert-to",
            "doc:MS Word 97",
            "--outdir",
            str(converted),
            str(docx_path),
        ]
        completed = subprocess.run(command, capture_output=True, check=False)
        doc_path = converted / "legacy-source.doc"
        if completed.returncode or not doc_path.is_file():
            raise RuntimeError(
                (completed.stderr or completed.stdout).decode(errors="replace")
            )
        legacy_body = doc_path.read_bytes()
        if not legacy_body.startswith(OLE_SIGNATURE):
            raise RuntimeError("LibreOffice fixture is not an OLE DOC")
        modern = convert_legacy_office(
            legacy_body,
            "application/msword",
            filename=doc_path.name,
        )
        blocks = extract_office_blocks(
            modern.body,
            modern.content_type,
            source_id="fixture://legacy-doc",
            artifact_id=uuid4(),
        ).blocks
        result["legacy_office"] = {
            "source_kind": modern.source_kind,
            "target_kind": modern.target_kind,
            "block_count": len(blocks),
            "text_found": any(
                "Revenue 2026" in block.normalized_text for block in blocks
            ),
        }

        csv_source = root / "legacy-table.csv"
        csv_source.write_text(
            "metric,year,value\nrevenue,2026,120\n",
            encoding="utf-8",
        )
        spreadsheet_fixture = root / "spreadsheet"
        spreadsheet_fixture.mkdir()
        spreadsheet_conversion = subprocess.run(
            [
                "soffice",
                "--headless",
                "--convert-to",
                "xls:MS Excel 97",
                "--outdir",
                str(spreadsheet_fixture),
                str(csv_source),
            ],
            capture_output=True,
            check=False,
        )
        xls_path = spreadsheet_fixture / "legacy-table.xls"
        if spreadsheet_conversion.returncode or not xls_path.is_file():
            raise RuntimeError(
                (
                    spreadsheet_conversion.stderr
                    or spreadsheet_conversion.stdout
                ).decode(errors="replace")
            )
        spreadsheet = convert_legacy_office(
            xls_path.read_bytes(),
            "application/vnd.ms-excel",
            filename=xls_path.name,
        )
        spreadsheet_blocks = extract_office_blocks(
            spreadsheet.body,
            spreadsheet.content_type,
            source_id="fixture://legacy-xls",
            artifact_id=uuid4(),
        ).blocks
        result["legacy_spreadsheet"] = {
            "source_kind": spreadsheet.source_kind,
            "target_kind": spreadsheet.target_kind,
            "block_count": len(spreadsheet_blocks),
            "text_found": any(
                "revenue" in block.normalized_text
                for block in spreadsheet_blocks
            ),
        }

    import extract_msg  # noqa: F401
    import faster_whisper  # noqa: F401
    import libarchive  # noqa: F401

    result["python_dependencies"] = {
        "extract_msg": "imported",
        "faster_whisper": "imported",
        "libarchive": "imported",
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
