import gzip
import io
import zipfile

import py7zr
import pytest

from trusted_researcher.acquisition.archive_extractor import (
    ArchiveExtractionError,
    ArchiveLimits,
    extract_archive,
)


def _zip(values: dict[str, bytes]) -> bytes:
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in values.items():
            archive.writestr(name, body)
    return target.getvalue()


def test_nested_archives_are_expanded_with_container_provenance() -> None:
    nested = gzip.compress("세계 시장 공시".encode())
    body = _zip({"reports/notice.txt.gz": nested, "table.csv": b"a,b\n1,2\n"})
    result = extract_archive(body, filename="bundle.zip", content_type="application/zip")
    assert result.archive_kind == "zip"
    assert len(result.members) == 2
    notice = next(member for member in result.members if member.path.endswith("notice.txt"))
    assert notice.body.decode() == "세계 시장 공시"
    assert notice.container_chain == ("bundle.zip", "reports/notice.txt.gz")
    assert any(record.archive_kind == "gzip" for record in result.records)


def test_path_traversal_is_rejected() -> None:
    body = _zip({"../outside.txt": b"no"})
    with pytest.raises(ArchiveExtractionError) as caught:
        extract_archive(body, filename="unsafe.zip")
    assert caught.value.code == "archive_unsafe_path"


def test_expanded_byte_limit_is_enforced() -> None:
    body = _zip({"large.txt": b"x" * 10_000})
    with pytest.raises(ArchiveExtractionError) as caught:
        extract_archive(
            body,
            filename="large.zip",
            limits=ArchiveLimits(
                maximum_member_bytes=20_000,
                maximum_expanded_bytes=5_000,
            ),
        )
    assert caught.value.code == "archive_expanded_size_limit"


def test_7z_is_actually_expanded() -> None:
    target = io.BytesIO()
    with py7zr.SevenZipFile(target, "w") as archive:
        archive.writestr("世界公告".encode(), "reports/notice.txt")
    result = extract_archive(
        target.getvalue(),
        filename="sample.7z",
        content_type="application/x-7z-compressed",
    )
    assert result.archive_kind == "7z"
    assert len(result.members) == 1
    assert result.members[0].path.endswith("reports/notice.txt")
    assert result.members[0].body.decode() == "世界公告"
