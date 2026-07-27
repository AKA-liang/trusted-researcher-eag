"""Installed-language-aware Tesseract selection.

Running every trained model on every page is slower and usually less accurate.
The selector uses the languages of the queries that discovered a source, keeps
English as a bounded fallback, and never requests a traineddata file that the
local Tesseract installation does not expose.
"""

from __future__ import annotations

from functools import lru_cache
import os
import subprocess

from pydantic import BaseModel, ConfigDict, Field


LANGUAGE_TO_TESSERACT: dict[str, str] = {
    "ar": "ara",
    "de": "deu",
    "en": "eng",
    "es": "spa",
    "fr": "fra",
    "he": "heb",
    "hi": "hin",
    "id": "ind",
    "it": "ita",
    "ja": "jpn",
    "ko": "kor",
    "nl": "nld",
    "pl": "pol",
    "pt": "por",
    "ru": "rus",
    "th": "tha",
    "tr": "tur",
    "uk": "ukr",
    "vi": "vie",
    "zh": "chi_sim",
    "zh-hant": "chi_tra",
    "zh-tw": "chi_tra",
    "zh-hk": "chi_tra",
}


class OCRLanguageSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requested_hints: list[str] = Field(default_factory=list)
    selected: str
    selected_models: list[str]
    installed_model_count: int = Field(ge=0)
    unavailable_requested_models: list[str] = Field(default_factory=list)
    decision: str


@lru_cache(maxsize=8)
def installed_tesseract_languages(executable: str) -> tuple[str, ...]:
    try:
        completed = subprocess.run(
            [executable, "--list-langs"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ()
    values = {
        line.strip()
        for line in completed.stdout.splitlines()
        if line.strip() and not line.casefold().startswith("list of available")
    }
    return tuple(sorted(values))


def select_ocr_language(
    language_hints: list[str] | tuple[str, ...] | set[str],
    *,
    executable: str | None = None,
    maximum_models: int = 3,
) -> OCRLanguageSelection:
    executable = executable or os.environ.get("TR_TESSERACT_EXECUTABLE", "tesseract")
    installed = set(installed_tesseract_languages(executable))
    hint_values = (
        sorted(language_hints)
        if isinstance(language_hints, set)
        else list(language_hints)
    )
    hints = list(dict.fromkeys(value.strip() for value in hint_values if value.strip()))
    requested: list[str] = []
    for hint in hints:
        normalized = hint.casefold().replace("_", "-")
        mapped = LANGUAGE_TO_TESSERACT.get(normalized)
        if mapped is None:
            mapped = LANGUAGE_TO_TESSERACT.get(normalized.split("-", 1)[0])
        if mapped and mapped not in requested:
            requested.append(mapped)
    if "eng" not in requested:
        requested.append("eng")
    if not requested:
        requested = ["eng", "chi_sim"]
    selected = [value for value in requested if value in installed][:maximum_models]
    unavailable = [value for value in requested if value not in installed]
    if not selected:
        selected = (
            [value for value in ("eng", "chi_sim") if value in installed]
            or sorted(installed)[:1]
            or ["eng"]
        )
    return OCRLanguageSelection(
        requested_hints=hints,
        selected="+".join(selected),
        selected_models=selected,
        installed_model_count=len(installed),
        unavailable_requested_models=unavailable,
        decision=(
            "query_language_models_plus_english_fallback"
            if hints else "default_installed_fallback"
        ),
    )
