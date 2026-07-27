"""Bounded, recursive extraction of public research archives.

Supported with the standard library: ZIP, TAR, TAR.GZ/TGZ, TAR.BZ2, TAR.XZ,
GZIP, BZIP2 and XZ. The ``archives`` dependency adds in-memory 7z extraction
and libarchive-backed RAR/RAR5 extraction. Every member remains bounded and
non-regular members are rejected without being followed or written to disk.
"""

from __future__ import annotations

import bz2
import gzip
import io
import lzma
import mimetypes
import stat
import tarfile
import zipfile
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict, Field


class ArchiveExtractionError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class ArchiveLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    maximum_depth: int = Field(default=3, ge=0, le=8)
    maximum_files: int = Field(default=2_000, ge=1, le=100_000)
    maximum_member_bytes: int = Field(default=64 * 1024 * 1024, ge=1)
    maximum_expanded_bytes: int = Field(default=512 * 1024 * 1024, ge=1)
    maximum_compression_ratio: float = Field(default=250.0, ge=1)


@dataclass(frozen=True, slots=True)
class ExtractedArchiveMember:
    path: str
    body: bytes
    content_type: str
    depth: int
    container_chain: tuple[str, ...]


class ArchiveRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    status: str
    archive_kind: str | None = None
    expanded_bytes: int = Field(default=0, ge=0)
    reason: str | None = None


@dataclass(slots=True)
class ArchiveExtractionResult:
    archive_kind: str
    members: list[ExtractedArchiveMember] = field(default_factory=list)
    records: list[ArchiveRecord] = field(default_factory=list)
    expanded_bytes: int = 0


def detect_archive_kind(body: bytes, content_type: str = "") -> str | None:
    media_type = content_type.split(";", 1)[0].strip().casefold()
    if body.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "7z"
    if body.startswith(b"Rar!\x1a\x07"):
        return "rar"
    if body.startswith(b"PK\x03\x04") or media_type in {
        "application/zip",
        "application/x-zip-compressed",
    }:
        return "zip"
    if body.startswith(b"\x1f\x8b") or media_type in {
        "application/gzip",
        "application/x-gzip",
    }:
        return "gzip"
    if body.startswith(b"BZh") or media_type == "application/x-bzip2":
        return "bzip2"
    if body.startswith(b"\xfd7zXZ\x00") or media_type in {
        "application/x-xz",
        "application/x-lzma",
    }:
        return "xz"
    if len(body) >= 262 and body[257:262] == b"ustar":
        return "tar"
    if media_type in {"application/x-tar", "application/tar"}:
        return "tar"
    return None


def _safe_path(value: str) -> str:
    normalized = value.replace("\\", "/").lstrip("/")
    path = PurePosixPath(normalized)
    if not normalized or path.is_absolute() or ".." in path.parts:
        raise ArchiveExtractionError("archive_unsafe_path", f"unsafe member path: {value!r}")
    if path.parts and ":" in path.parts[0]:
        raise ArchiveExtractionError("archive_unsafe_path", f"drive path in member: {value!r}")
    return str(path)


def _member_type(path: str, body: bytes) -> str:
    guessed = mimetypes.guess_type(path)[0]
    if body.startswith(b"%PDF-"):
        return "application/pdf"
    if body.startswith(b"PK\x03\x04"):
        return guessed or "application/zip"
    if body.lstrip().startswith((b"{", b"[")):
        return "application/json"
    if body.lstrip().startswith(b"<"):
        return guessed or "application/xml"
    return guessed or "application/octet-stream"


def _looks_like_ooxml(body: bytes) -> bool:
    if not body.startswith(b"PK\x03\x04"):
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            names = set(archive.namelist())
    except (OSError, zipfile.BadZipFile):
        return False
    return "[Content_Types].xml" in names and any(
        name.startswith(("word/", "xl/", "ppt/")) for name in names
    )


@dataclass(slots=True)
class _Budget:
    limits: ArchiveLimits
    files: int = 0
    expanded: int = 0

    def consume(self, path: str, size: int, compressed_size: int | None = None) -> None:
        if size > self.limits.maximum_member_bytes:
            raise ArchiveExtractionError(
                "archive_member_too_large", f"{path} expands to {size} bytes"
            )
        if self.files + 1 > self.limits.maximum_files:
            raise ArchiveExtractionError("archive_file_limit", "archive file-count limit exceeded")
        if self.expanded + size > self.limits.maximum_expanded_bytes:
            raise ArchiveExtractionError(
                "archive_expanded_size_limit", "archive expanded-byte limit exceeded"
            )
        if (
            compressed_size is not None
            and compressed_size > 0
            and size / compressed_size > self.limits.maximum_compression_ratio
        ):
            raise ArchiveExtractionError(
                "archive_compression_ratio_limit",
                f"{path} compression ratio exceeds limit",
            )
        self.files += 1
        self.expanded += size


def _read_limited(stream: object, limit: int) -> bytes:
    data = stream.read(limit + 1)  # type: ignore[attr-defined]
    if len(data) > limit:
        raise ArchiveExtractionError("archive_member_too_large", "decompressed stream exceeds limit")
    return data


def extract_archive(
    body: bytes,
    *,
    filename: str = "archive",
    content_type: str = "application/octet-stream",
    limits: ArchiveLimits | None = None,
) -> ArchiveExtractionResult:
    limits = limits or ArchiveLimits()
    root_kind = detect_archive_kind(body, content_type)
    if root_kind is None:
        raise ArchiveExtractionError("not_an_archive", "input is not a recognized archive")
    result = ArchiveExtractionResult(archive_kind=root_kind)
    budget = _Budget(limits)

    def emit_or_recurse(
        member_body: bytes,
        member_path: str,
        depth: int,
        chain: tuple[str, ...],
        compressed_size: int | None,
    ) -> None:
        safe = _safe_path(member_path)
        budget.consume(safe, len(member_body), compressed_size)
        nested_kind = None if _looks_like_ooxml(member_body) else detect_archive_kind(
            member_body, _member_type(safe, member_body)
        )
        full_path = "!/".join((*chain, safe))
        if nested_kind and depth < limits.maximum_depth:
            result.records.append(
                ArchiveRecord(
                    path=full_path,
                    status="expanded",
                    archive_kind=nested_kind,
                    expanded_bytes=len(member_body),
                )
            )
            walk(member_body, safe, nested_kind, depth + 1, (*chain, safe))
            return
        if nested_kind and depth >= limits.maximum_depth:
            result.records.append(
                ArchiveRecord(
                    path=full_path,
                    status="depth_limited",
                    archive_kind=nested_kind,
                    expanded_bytes=len(member_body),
                    reason="archive_maximum_depth",
                )
            )
        result.members.append(
            ExtractedArchiveMember(
                path=full_path,
                body=member_body,
                content_type=_member_type(safe, member_body),
                depth=depth,
                container_chain=chain,
            )
        )
        result.records.append(
            ArchiveRecord(path=full_path, status="extracted", expanded_bytes=len(member_body))
        )

    def walk(
        archive_body: bytes,
        archive_name: str,
        kind: str,
        depth: int,
        chain: tuple[str, ...],
    ) -> None:
        if kind == "7z":
            try:
                import py7zr
                from py7zr.io import BytesIOFactory
            except ImportError as error:
                raise ArchiveExtractionError(
                    "archive_format_dependency_unavailable",
                    "7z extraction requires the 'archives' optional dependency",
                ) from error
            try:
                with py7zr.SevenZipFile(io.BytesIO(archive_body), mode="r") as archive:
                    infos = archive.list()
                    for info in infos:
                        if info.is_directory:
                            continue
                        safe = _safe_path(info.filename)
                        if info.uncompressed > limits.maximum_member_bytes:
                            raise ArchiveExtractionError(
                                "archive_member_too_large", f"{safe} exceeds member limit"
                            )
                    factory = BytesIOFactory(limits.maximum_member_bytes)
                    archive.extractall(factory=factory)
                    for info in infos:
                        if info.is_directory:
                            continue
                        safe = _safe_path(info.filename)
                        stream = factory.get(info.filename)
                        stream.seek(0)
                        member_body = _read_limited(
                            stream, limits.maximum_member_bytes
                        )
                        emit_or_recurse(
                            member_body,
                            safe,
                            depth,
                            chain,
                            int(info.compressed or 0),
                        )
            except ArchiveExtractionError:
                raise
            except Exception as error:
                code = (
                    "archive_encrypted"
                    if "password" in str(error).casefold()
                    else "archive_corrupt"
                )
                raise ArchiveExtractionError(code, str(error)) from error
            return
        if kind == "rar":
            try:
                import libarchive
                from libarchive.exception import ArchiveError
            except (ImportError, OSError, TypeError) as error:
                raise ArchiveExtractionError(
                    "archive_format_dependency_unavailable",
                    "RAR extraction requires libarchive and the 'archives' dependency",
                ) from error
            try:
                with libarchive.memory_reader(archive_body) as archive:
                    for entry in archive:
                        if entry.isdir:
                            continue
                        safe = _safe_path(entry.pathname)
                        if not entry.isfile:
                            result.records.append(
                                ArchiveRecord(
                                    path="!/".join((*chain, safe)),
                                    status="rejected",
                                    archive_kind="rar",
                                    reason="archive_non_regular_member_rejected",
                                )
                            )
                            continue
                        declared_size = int(entry.size or 0)
                        if declared_size > limits.maximum_member_bytes:
                            raise ArchiveExtractionError(
                                "archive_member_too_large", f"{safe} exceeds member limit"
                            )
                        chunks: list[bytes] = []
                        observed = 0
                        for chunk in entry.get_blocks():
                            observed += len(chunk)
                            if observed > limits.maximum_member_bytes:
                                raise ArchiveExtractionError(
                                    "archive_member_too_large",
                                    f"{safe} exceeds member limit",
                                )
                            chunks.append(chunk)
                        emit_or_recurse(
                            b"".join(chunks), safe, depth, chain, None
                        )
            except ArchiveExtractionError:
                raise
            except ArchiveError as error:
                code = (
                    "archive_encrypted"
                    if "passphrase" in str(error).casefold()
                    else "archive_corrupt"
                )
                raise ArchiveExtractionError(code, str(error)) from error
            return
        if kind == "zip":
            try:
                with zipfile.ZipFile(io.BytesIO(archive_body)) as archive:
                    for info in archive.infolist():
                        if info.is_dir():
                            continue
                        safe = _safe_path(info.filename)
                        mode = info.external_attr >> 16
                        if stat.S_ISLNK(mode):
                            raise ArchiveExtractionError(
                                "archive_link_rejected", f"symbolic link rejected: {safe}"
                            )
                        if info.flag_bits & 0x1:
                            raise ArchiveExtractionError(
                                "archive_encrypted", f"encrypted member rejected: {safe}"
                            )
                        if info.file_size > limits.maximum_member_bytes:
                            raise ArchiveExtractionError(
                                "archive_member_too_large", f"{safe} exceeds member limit"
                            )
                        with archive.open(info) as member_stream:
                            member_body = _read_limited(
                                member_stream, limits.maximum_member_bytes
                            )
                        emit_or_recurse(
                            member_body, safe, depth, chain, info.compress_size
                        )
            except zipfile.BadZipFile as error:
                raise ArchiveExtractionError("archive_corrupt", str(error)) from error
            return
        if kind == "tar":
            try:
                with tarfile.open(fileobj=io.BytesIO(archive_body), mode="r:*") as archive:
                    for info in archive:
                        if info.isdir():
                            continue
                        safe = _safe_path(info.name)
                        if not info.isfile():
                            raise ArchiveExtractionError(
                                "archive_link_rejected", f"non-regular TAR member rejected: {safe}"
                            )
                        stream = archive.extractfile(info)
                        if stream is None:
                            continue
                        member_body = _read_limited(stream, limits.maximum_member_bytes)
                        emit_or_recurse(member_body, safe, depth, chain, None)
            except tarfile.TarError as error:
                raise ArchiveExtractionError("archive_corrupt", str(error)) from error
            return
        suffix = {
            "gzip": ".gz",
            "bzip2": ".bz2",
            "xz": ".xz",
        }[kind]
        member_name = archive_name[:-len(suffix)] if archive_name.casefold().endswith(suffix) else (
            f"{archive_name}.decompressed"
        )
        try:
            if kind == "gzip":
                with gzip.GzipFile(fileobj=io.BytesIO(archive_body)) as stream:
                    member_body = _read_limited(stream, limits.maximum_member_bytes)
            elif kind == "bzip2":
                with bz2.BZ2File(io.BytesIO(archive_body)) as stream:
                    member_body = _read_limited(stream, limits.maximum_member_bytes)
            else:
                with lzma.LZMAFile(io.BytesIO(archive_body)) as stream:
                    member_body = _read_limited(stream, limits.maximum_member_bytes)
        except (OSError, EOFError, lzma.LZMAError) as error:
            raise ArchiveExtractionError("archive_corrupt", str(error)) from error
        emit_or_recurse(member_body, member_name, depth, chain, len(archive_body))

    walk(body, filename, root_kind, 1, (filename,))
    result.expanded_bytes = budget.expanded
    return result
