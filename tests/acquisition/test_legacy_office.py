from pathlib import Path
from types import SimpleNamespace

from trusted_researcher.acquisition import legacy_office


def test_legacy_office_detection_requires_ole_and_specific_type() -> None:
    body = legacy_office.OLE_SIGNATURE + b"fixture"
    assert (
        legacy_office.detect_legacy_office_kind(
            body, "application/msword", filename="report.doc"
        )
        == "doc"
    )
    assert (
        legacy_office.detect_legacy_office_kind(
            body, "application/octet-stream", filename="table.xls"
        )
        == "xls"
    )
    assert legacy_office.detect_legacy_office_kind(b"not-ole", "application/msword") is None


def test_conversion_uses_target_ooxml_kind(monkeypatch, tmp_path: Path) -> None:
    body = legacy_office.OLE_SIGNATURE + b"fixture"
    monkeypatch.setattr(legacy_office.shutil, "which", lambda _: "soffice")
    monkeypatch.setattr(legacy_office, "_soffice_version", lambda _: "fixture-1")

    def fake_run(arguments, **kwargs):
        output = Path(arguments[arguments.index("--outdir") + 1])
        (output / "source.docx").write_bytes(b"PK\x03\x04fixture-ooxml")
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(legacy_office.subprocess, "run", fake_run)
    result = legacy_office.convert_legacy_office(
        body,
        "application/msword",
        filename="source.doc",
    )
    assert result.source_kind == "doc"
    assert result.target_kind == "docx"
    assert result.content_type.endswith("wordprocessingml.document")
    assert result.body.startswith(b"PK\x03\x04")
