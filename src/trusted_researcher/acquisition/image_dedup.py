"""Exact, perceptual, and OCR-semantic duplicate decisions for raster assets."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .image_extractor import ImageFingerprint


_TOKEN = re.compile(r"[\w\u3400-\u9fff]+", re.UNICODE)


@dataclass(frozen=True, slots=True)
class ImageSimilarity:
    duplicate: bool
    reason: str | None
    hamming_distance: int
    ocr_jaccard: float
    label_jaccard: float


def _tokens(value: str) -> set[str]:
    return {token.casefold() for token in _TOKEN.findall(value) if len(token) > 1}


def _jaccard(left: set[str], right: set[str]) -> float:
    if not left and not right:
        return 0.0
    return len(left & right) / len(left | right)


def compare_images(
    left: ImageFingerprint,
    right: ImageFingerprint,
    *,
    left_ocr: str = "",
    right_ocr: str = "",
    left_labels: tuple[str, ...] = (),
    right_labels: tuple[str, ...] = (),
    maximum_hamming_distance: int = 6,
) -> ImageSimilarity:
    hamming = (int(left.dhash, 16) ^ int(right.dhash, 16)).bit_count()
    ocr = _jaccard(_tokens(left_ocr), _tokens(right_ocr))
    labels = _jaccard(_tokens(" ".join(left_labels)), _tokens(" ".join(right_labels)))
    if left.sha256 == right.sha256:
        return ImageSimilarity(True, "exact_sha256", hamming, ocr, labels)
    perceptual = hamming <= maximum_hamming_distance
    semantic = ocr >= 0.82 or (ocr >= 0.6 and labels >= 0.6)
    if perceptual and (semantic or not left_ocr or not right_ocr):
        return ImageSimilarity(True, "perceptual_and_semantic", hamming, ocr, labels)
    return ImageSimilarity(False, None, hamming, ocr, labels)
