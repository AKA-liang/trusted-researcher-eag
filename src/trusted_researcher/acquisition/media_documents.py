"""Bounded metadata, subtitle, and speech extraction for audio/video evidence."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Any, Callable, Iterable


class MediaExtractionError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class TranscriptSegment:
    start_seconds: float
    end_seconds: float
    text: str


@dataclass(frozen=True, slots=True)
class MediaDocument:
    kind: str
    markdown: bytes
    duration_seconds: float | None
    detected_language: str | None
    language_probability: float | None
    segment_count: int
    subtitle_stream_count: int
    metadata: dict[str, Any]
    transcriber: str
    model: str
    warnings: tuple[str, ...]


def detect_media_kind(body: bytes, content_type: str, *, filename: str = "") -> str | None:
    media_type = content_type.split(";", 1)[0].casefold()
    if media_type.startswith("audio/"):
        return "audio"
    if media_type.startswith("video/"):
        return "video"
    suffix = Path(filename).suffix.casefold()
    if suffix in {".mp3", ".wav", ".m4a", ".flac", ".ogg", ".opus", ".aac"}:
        return "audio"
    if suffix in {".mp4", ".mkv", ".mov", ".webm", ".avi", ".mpeg", ".mpg"}:
        return "video"
    if body.startswith((b"ID3", b"RIFF", b"fLaC", b"OggS")):
        return "audio"
    if len(body) > 12 and body[4:12] in {b"ftypisom", b"ftypmp42", b"ftypM4A "}:
        return "video" if b"vide" in body[:4096] else "audio"
    return None


def _timestamp(value: float) -> str:
    milliseconds = max(0, round(value * 1000))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, milliseconds = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{milliseconds:03d}"


def _probe(source: Path, executable: str) -> dict[str, Any]:
    completed = subprocess.run(
        [
            executable,
            "-v",
            "error",
            "-show_format",
            "-show_streams",
            "-show_chapters",
            "-of",
            "json",
            str(source),
        ],
        capture_output=True,
        timeout=60,
        check=False,
    )
    if completed.returncode:
        raise MediaExtractionError(
            "media_probe_failed",
            completed.stderr.decode("utf-8", errors="replace")[:1000],
        )
    try:
        value = json.loads(completed.stdout)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise MediaExtractionError("media_probe_invalid", str(error)) from error
    return value if isinstance(value, dict) else {}


def _embedded_subtitles(
    source: Path,
    probe: dict[str, Any],
    executable: str,
    *,
    maximum_streams: int = 4,
) -> list[tuple[str, str]]:
    values: list[tuple[str, str]] = []
    streams = probe.get("streams") if isinstance(probe.get("streams"), list) else []
    for stream in streams:
        if (
            not isinstance(stream, dict)
            or stream.get("codec_type") != "subtitle"
            or len(values) >= maximum_streams
        ):
            continue
        index = stream.get("index")
        completed = subprocess.run(
            [
                executable,
                "-v",
                "error",
                "-i",
                str(source),
                "-map",
                f"0:{index}",
                "-f",
                "webvtt",
                "pipe:1",
            ],
            capture_output=True,
            timeout=90,
            check=False,
        )
        if completed.returncode == 0 and completed.stdout:
            tags = stream.get("tags") if isinstance(stream.get("tags"), dict) else {}
            values.append(
                (
                    str(tags.get("language") or f"stream-{index}"),
                    completed.stdout.decode("utf-8", errors="replace")[:5_000_000],
                )
            )
    return values


def _whisper_segments(source: Path) -> tuple[list[TranscriptSegment], str | None, float | None, str]:
    try:
        from faster_whisper import WhisperModel
    except ImportError as error:
        raise MediaExtractionError(
            "media_transcription_dependency_unavailable",
            "install the 'media' optional dependency for local speech recognition",
        ) from error
    model_name = os.environ.get("TR_WHISPER_MODEL", "small")
    device = os.environ.get("TR_WHISPER_DEVICE", "cpu")
    compute_type = os.environ.get("TR_WHISPER_COMPUTE_TYPE", "int8")
    download_root = os.environ.get("TR_WHISPER_MODEL_DIR")
    try:
        model = WhisperModel(
            model_name,
            device=device,
            compute_type=compute_type,
            download_root=download_root,
        )
        raw_segments, info = model.transcribe(
            str(source),
            beam_size=5,
            vad_filter=True,
            word_timestamps=False,
        )
    except (OSError, RuntimeError, ValueError) as error:
        raise MediaExtractionError(
            "media_transcription_failed",
            f"faster-whisper/{model_name}: {str(error)[:1000]}",
        ) from error
    segments = [
        TranscriptSegment(
            start_seconds=float(segment.start),
            end_seconds=float(segment.end),
            text=" ".join(str(segment.text).split()),
        )
        for segment in raw_segments
        if str(segment.text).strip()
    ]
    return (
        segments,
        str(getattr(info, "language", "") or "") or None,
        float(getattr(info, "language_probability", 0.0)),
        model_name,
    )


def normalize_media_document(
    body: bytes,
    content_type: str,
    *,
    filename: str,
    transcriber: Callable[
        [Path], tuple[list[TranscriptSegment], str | None, float | None, str]
    ] | None = None,
    maximum_duration_seconds: float = 8 * 60 * 60,
) -> MediaDocument:
    kind = detect_media_kind(body, content_type, filename=filename)
    if kind is None:
        raise MediaExtractionError("not_media", "input is not recognized audio/video")
    ffprobe = shutil.which(os.environ.get("TR_FFPROBE_EXECUTABLE", "ffprobe"))
    ffmpeg = shutil.which(os.environ.get("TR_FFMPEG_EXECUTABLE", "ffmpeg"))
    if ffprobe is None or ffmpeg is None:
        raise MediaExtractionError(
            "media_dependency_unavailable", "ffmpeg and ffprobe are required"
        )
    suffix = Path(filename).suffix or (".mp3" if kind == "audio" else ".mp4")
    with tempfile.TemporaryDirectory(prefix="eag-media-") as directory:
        source = Path(directory) / f"source{suffix}"
        source.write_bytes(body)
        probe = _probe(source, ffprobe)
        format_value = probe.get("format") if isinstance(probe.get("format"), dict) else {}
        try:
            duration = float(format_value.get("duration"))
        except (TypeError, ValueError):
            duration = None
        if duration is not None and duration > maximum_duration_seconds:
            raise MediaExtractionError(
                "media_duration_limit",
                f"media duration {duration:.1f}s exceeds limit",
            )
        subtitles = _embedded_subtitles(source, probe, ffmpeg)
        segments, language, probability, model = (
            transcriber or _whisper_segments
        )(source)
    lines = [
        f"# {kind.title()} transcript",
        "",
        f"- Duration seconds: {duration}",
        f"- Detected language: {language}",
        f"- Language probability: {probability}",
        f"- Transcriber: faster-whisper/{model}",
        "",
    ]
    for subtitle_language, subtitle in subtitles:
        lines.extend(
            [
                f"## Embedded subtitles ({subtitle_language})",
                "",
                subtitle,
                "",
            ]
        )
    lines.extend(["## Speech transcript", ""])
    lines.extend(
        f"[{_timestamp(segment.start_seconds)} --> {_timestamp(segment.end_seconds)}] {segment.text}"
        for segment in segments
    )
    return MediaDocument(
        kind=kind,
        markdown=("\n".join(lines) + "\n").encode(),
        duration_seconds=duration,
        detected_language=language,
        language_probability=probability,
        segment_count=len(segments),
        subtitle_stream_count=len(subtitles),
        metadata=probe,
        transcriber="faster-whisper",
        model=model,
        warnings=(),
    )
