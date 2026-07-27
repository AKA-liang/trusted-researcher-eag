"""Conversion gateway for legacy binary DOC/XLS/PPT documents."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from dataclasses import dataclass


OLE_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_KINDS = {
    ".doc": ("doc", "docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    ".xls": ("xls", "xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    ".ppt": ("ppt", "pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
}
_MEDIA_TYPES = {
    "application/msword": ".doc",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.ms-powerpoint": ".ppt",
}


class LegacyOfficeError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class LegacyOfficeConversion:
    source_kind: str
    target_kind: str
    body: bytes
    content_type: str
    converter: str
    converter_version: str


def detect_legacy_office_kind(
    body: bytes,
    content_type: str,
    *,
    filename: str = "",
) -> str | None:
    if not body.startswith(OLE_SIGNATURE):
        return None
    media_type = content_type.split(";", 1)[0].casefold()
    suffix = _MEDIA_TYPES.get(media_type) or Path(filename).suffix.casefold()
    value = _KINDS.get(suffix)
    return value[0] if value else None


def _soffice_version(executable: str) -> str:
    try:
        completed = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return (completed.stdout or completed.stderr).strip()[:160] or "unknown"


def convert_legacy_office(
    body: bytes,
    content_type: str,
    *,
    filename: str,
    executable: str | None = None,
    timeout_seconds: float = 180,
) -> LegacyOfficeConversion:
    source_kind = detect_legacy_office_kind(
        body, content_type, filename=filename
    )
    if source_kind is None:
        raise LegacyOfficeError(
            "not_legacy_office", "input is not an identified DOC/XLS/PPT file"
        )
    executable = executable or os.environ.get("TR_SOFFICE_EXECUTABLE", "soffice")
    resolved = shutil.which(executable)
    if resolved is None:
        raise LegacyOfficeError(
            "legacy_office_dependency_unavailable",
            f"LibreOffice executable is unavailable: {executable}",
        )
    source_suffix = f".{source_kind}"
    target_extension, target_content_type = next(
        (value[1], value[2])
        for suffix, value in _KINDS.items()
        if suffix == source_suffix
    )
    with tempfile.TemporaryDirectory(prefix="eag-legacy-office-") as directory:
        root = Path(directory)
        source = root / f"source{source_suffix}"
        output = root / "converted"
        profile = root / "libreoffice-profile"
        output.mkdir()
        source.write_bytes(body)
        try:
            completed = subprocess.run(
                [
                    resolved,
                    "--headless",
                    "--nologo",
                    "--nodefault",
                    "--nolockcheck",
                    f"-env:UserInstallation={profile.as_uri()}",
                    "--convert-to",
                    target_extension,
                    "--outdir",
                    str(output),
                    str(source),
                ],
                capture_output=True,
                timeout=timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise LegacyOfficeError(
                "legacy_office_conversion_timeout",
                f"LibreOffice exceeded {timeout_seconds} seconds",
            ) from error
        target = output / f"source.{target_extension}"
        if completed.returncode or not target.is_file():
            message = (completed.stderr or completed.stdout).decode(
                "utf-8", errors="replace"
            ).strip()
            raise LegacyOfficeError(
                "legacy_office_conversion_failed",
                message[:1000] or f"LibreOffice exited {completed.returncode}",
            )
        converted = target.read_bytes()
    if not converted.startswith(b"PK\x03\x04"):
        raise LegacyOfficeError(
            "legacy_office_conversion_invalid",
            "LibreOffice output is not an OOXML ZIP container",
        )
    return LegacyOfficeConversion(
        source_kind=source_kind,
        target_kind=target_extension,
        body=converted,
        content_type=target_content_type,
        converter="libreoffice",
        converter_version=_soffice_version(resolved),
    )
