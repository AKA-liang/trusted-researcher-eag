"""Raster validation, OCR, optional web-vision enrichment, and locator replay."""

from __future__ import annotations

import base64
import csv
import hashlib
from io import BytesIO, StringIO
import os
import subprocess
from dataclasses import dataclass
from typing import Any, Callable
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx

from .contracts import BlockType, ImageLocator, ParsedBlock
from .html_blocks import ReplayResult, normalize_text, sha256_text


PARSER_NAME = "eag-image-ocr"
PARSER_VERSION = "0.1.0"
DEFAULT_OCR_LANGUAGE = "eng+chi_sim"


class ImageExtractionError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class ImageFingerprint:
    sha256: str
    dhash: str
    width: int
    height: int
    image_format: str


@dataclass(frozen=True, slots=True)
class ImageExtractionResult:
    blocks: tuple[ParsedBlock, ...]
    fingerprint: ImageFingerprint
    ocr_engine: str | None
    ocr_engine_version: str | None
    ocr_language: str | None
    warnings: tuple[str, ...]

    @property
    def evidence_usable(self) -> bool:
        return bool(self.blocks)


@dataclass(frozen=True, slots=True)
class VisionWebMatch:
    url: str
    match_type: str
    score: float | None = None


@dataclass(frozen=True, slots=True)
class VisionAnalysis:
    full_text: str
    labels: tuple[str, ...]
    logos: tuple[str, ...]
    web_entities: tuple[str, ...]
    web_matches: tuple[VisionWebMatch, ...]
    best_guess_labels: tuple[str, ...]


def _load_image(raw: bytes) -> tuple[Any, str, int, int]:
    try:
        from PIL import Image, UnidentifiedImageError
    except ImportError as error:
        raise ImageExtractionError(
            "image_dependency_unavailable", "install the 'pdf' optional dependency for Pillow"
        ) from error
    try:
        image = Image.open(BytesIO(raw))
        image.verify()
        image = Image.open(BytesIO(raw))
        image.load()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
        raise ImageExtractionError("image_invalid", f"invalid or unsafe raster image: {type(error).__name__}") from error
    width, height = image.size
    if width <= 0 or height <= 0 or width * height > 100_000_000:
        raise ImageExtractionError("image_dimensions_unsafe", f"unsafe image dimensions: {width}x{height}")
    return image, str(image.format or "unknown").lower(), width, height


def _dhash(image: Any) -> str:
    try:
        from PIL import Image
    except ImportError as error:
        raise ImageExtractionError("image_dependency_unavailable", "Pillow is unavailable") from error
    resampling = getattr(Image, "Resampling", Image).LANCZOS
    resized = image.convert("L").resize((9, 8), resampling)
    pixel_reader = getattr(resized, "get_flattened_data", resized.getdata)
    pixels = list(pixel_reader())
    value = 0
    for row in range(8):
        for column in range(8):
            value = (value << 1) | int(pixels[row * 9 + column] > pixels[row * 9 + column + 1])
    return f"{value:016x}"


def image_fingerprint(raw: bytes) -> ImageFingerprint:
    image, image_format, width, height = _load_image(raw)
    return ImageFingerprint(hashlib.sha256(raw).hexdigest(), _dhash(image), width, height, image_format)


def _tesseract_version(executable: str) -> str:
    try:
        completed = subprocess.run(
            [executable, "--version"], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return (completed.stdout or completed.stderr).splitlines()[0].strip()[:100] or "unknown"


def _run_tesseract(raw: bytes, language: str, executable: str) -> str:
    try:
        completed = subprocess.run(
            [executable, "stdin", "stdout", "-l", language, "tsv"],
            input=raw,
            capture_output=True,
            timeout=120,
            check=False,
        )
    except FileNotFoundError as error:
        raise ImageExtractionError("image_ocr_dependency_unavailable", f"Tesseract is unavailable: {executable}") from error
    except subprocess.TimeoutExpired as error:
        raise ImageExtractionError("image_ocr_timeout", "Tesseract exceeded 120 seconds") from error
    if completed.returncode != 0:
        raise ImageExtractionError("image_ocr_failed", f"Tesseract exited with status {completed.returncode}")
    return completed.stdout.decode("utf-8", errors="replace")


def _tsv_lines(tsv: str) -> list[tuple[str, tuple[int, int, int, int]]]:
    grouped: dict[tuple[str, str, str, str], list[dict[str, str]]] = {}
    reader = csv.DictReader(StringIO(tsv), delimiter="\t")
    for row in reader:
        text = normalize_text(row.get("text", ""))
        if not text or row.get("level") != "5":
            continue
        key = (row.get("page_num", ""), row.get("block_num", ""), row.get("par_num", ""), row.get("line_num", ""))
        grouped.setdefault(key, []).append(row)
    lines: list[tuple[str, tuple[int, int, int, int]]] = []
    for rows in grouped.values():
        text = normalize_text(" ".join(row.get("text", "") for row in rows))
        if len(text) < 2:
            continue
        left = min(int(row.get("left") or 0) for row in rows)
        top = min(int(row.get("top") or 0) for row in rows)
        right = max(int(row.get("left") or 0) + int(row.get("width") or 0) for row in rows)
        bottom = max(int(row.get("top") or 0) + int(row.get("height") or 0) for row in rows)
        lines.append((text, (left, top, right, bottom)))
    return lines


def extract_image_blocks(
    raw: bytes,
    *,
    source_id: str,
    artifact_id: UUID,
    ocr_language: str = DEFAULT_OCR_LANGUAGE,
    tsv: str | None = None,
    executable: str | None = None,
) -> ImageExtractionResult:
    fingerprint = image_fingerprint(raw)
    executable = executable or os.environ.get("TR_TESSERACT_EXECUTABLE", "tesseract")
    warnings: list[str] = []
    version = _tesseract_version(executable)
    if tsv is None:
        tsv = _run_tesseract(raw, ocr_language, executable)
    lines = _tsv_lines(tsv)
    blocks: list[ParsedBlock] = []
    for item_index, (text, bbox) in enumerate(lines):
        text_hash = sha256_text(text)
        blocks.append(
            ParsedBlock(
                id=uuid5(NAMESPACE_URL, f"{source_id}|{fingerprint.sha256}|ocr|{item_index}|{bbox}|{text_hash}"),
                source_id=source_id,
                artifact_id=artifact_id,
                parser=PARSER_NAME,
                parser_version=PARSER_VERSION,
                block_type=BlockType.PARAGRAPH,
                text=text,
                normalized_text=text,
                text_sha256=text_hash,
                sequence=item_index,
                locator=ImageLocator(
                    artifact_sha256=fingerprint.sha256,
                    bbox=bbox,
                    item_index=item_index,
                    exact_quote=text,
                    engine="tesseract",
                    engine_version=version,
                    ocr_language=ocr_language,
                ),
            )
        )
    if not blocks:
        warnings.append("image_ocr_returned_no_text")
    return ImageExtractionResult(tuple(blocks), fingerprint, "tesseract", version, ocr_language, tuple(warnings))


def replay_image_locator(
    raw: bytes,
    locator: ImageLocator,
    *,
    tsv: str | None = None,
    executable: str | None = None,
) -> ReplayResult:
    if hashlib.sha256(raw).hexdigest() != locator.artifact_sha256:
        return ReplayResult(False, "artifact_sha256_mismatch")
    try:
        result = extract_image_blocks(
            raw,
            source_id="replay",
            artifact_id=UUID(int=0),
            ocr_language=locator.ocr_language or DEFAULT_OCR_LANGUAGE,
            tsv=tsv,
            executable=executable,
        )
    except ImageExtractionError as error:
        return ReplayResult(False, error.code)
    if locator.item_index >= len(result.blocks):
        return ReplayResult(False, "image_item_not_found")
    candidate = result.blocks[locator.item_index].locator
    if candidate.bbox != locator.bbox:
        return ReplayResult(False, "bbox_mismatch")
    if candidate.exact_quote != locator.exact_quote:
        return ReplayResult(False, "exact_quote_mismatch")
    return ReplayResult(True, None)


def replay_image_locators(
    raw: bytes,
    locators: list[ImageLocator],
    *,
    tsv: str | None = None,
    executable: str | None = None,
) -> list[ReplayResult]:
    if not locators:
        return []
    digest = hashlib.sha256(raw).hexdigest()
    if any(locator.artifact_sha256 != digest for locator in locators):
        return [
            ReplayResult(False, "artifact_sha256_mismatch")
            if locator.artifact_sha256 != digest
            else ReplayResult(False, "batch_contains_mixed_artifacts")
            for locator in locators
        ]
    try:
        result = extract_image_blocks(
            raw,
            source_id="replay",
            artifact_id=UUID(int=0),
            ocr_language=locators[0].ocr_language or DEFAULT_OCR_LANGUAGE,
            tsv=tsv,
            executable=executable,
        )
    except ImageExtractionError as error:
        return [ReplayResult(False, error.code) for _ in locators]
    output: list[ReplayResult] = []
    for locator in locators:
        if locator.item_index >= len(result.blocks):
            output.append(ReplayResult(False, "image_item_not_found"))
            continue
        candidate = result.blocks[locator.item_index].locator
        if candidate.bbox != locator.bbox:
            output.append(ReplayResult(False, "bbox_mismatch"))
        elif candidate.exact_quote != locator.exact_quote:
            output.append(ReplayResult(False, "exact_quote_mismatch"))
        else:
            output.append(ReplayResult(True, None))
    return output


class GoogleCloudVisionClient:
    """Optional OCR/labels/logos/web-detection connector using the official REST API."""

    def __init__(self, client: httpx.AsyncClient, api_key: str, *, endpoint: str = "https://vision.googleapis.com/v1/images:annotate") -> None:
        self.client = client
        self.api_key = api_key
        self.endpoint = endpoint

    async def analyze(self, raw: bytes, *, max_results: int = 20) -> VisionAnalysis:
        response = await self.client.post(
            self.endpoint,
            params={"key": self.api_key},
            json={
                "requests": [
                    {
                        "image": {"content": base64.b64encode(raw).decode("ascii")},
                        "features": [
                            {"type": "TEXT_DETECTION"},
                            {"type": "LABEL_DETECTION", "maxResults": max_results},
                            {"type": "LOGO_DETECTION", "maxResults": max_results},
                            {"type": "WEB_DETECTION", "maxResults": max_results},
                        ],
                    }
                ]
            },
            timeout=60,
        )
        if response.status_code >= 400:
            raise ImageExtractionError("vision_http_error", f"Google Vision HTTP {response.status_code}")
        try:
            payload = response.json()["responses"][0]
        except (ValueError, KeyError, IndexError, TypeError) as error:
            raise ImageExtractionError("vision_response_invalid", "Google Vision returned an invalid response") from error
        if payload.get("error"):
            code = payload["error"].get("code", "unknown") if isinstance(payload["error"], dict) else "unknown"
            raise ImageExtractionError("vision_api_error", f"Google Vision API error {code}")
        web = payload.get("webDetection") or {}
        matches: list[VisionWebMatch] = []
        for key, match_type in (
            ("pagesWithMatchingImages", "page"),
            ("fullMatchingImages", "full"),
            ("partialMatchingImages", "partial"),
            ("visuallySimilarImages", "similar"),
        ):
            for item in web.get(key) or []:
                url = item.get("url")
                if isinstance(url, str) and url.startswith(("http://", "https://")):
                    score = item.get("score")
                    matches.append(VisionWebMatch(url, match_type, float(score) if isinstance(score, (int, float)) else None))
        return VisionAnalysis(
            full_text=normalize_text((payload.get("fullTextAnnotation") or {}).get("text", "")),
            labels=tuple(item.get("description", "") for item in payload.get("labelAnnotations") or [] if item.get("description")),
            logos=tuple(item.get("description", "") for item in payload.get("logoAnnotations") or [] if item.get("description")),
            web_entities=tuple(item.get("description", "") for item in web.get("webEntities") or [] if item.get("description")),
            web_matches=tuple(matches),
            best_guess_labels=tuple(item.get("label", "") for item in web.get("bestGuessLabels") or [] if item.get("label")),
        )
