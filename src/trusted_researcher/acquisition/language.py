"""Conservative language profiling for evidence acquired from any jurisdiction.

This module deliberately separates *declared* language from script inference.  A
Latin-script document without a trustworthy declaration is not silently labelled
English: it remains ``und-Latn`` until a model or a dedicated classifier resolves
it.  That distinction is important when language controls search, translation,
and evidence review.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter

from pydantic import BaseModel, ConfigDict, Field


_LANGUAGE_TAG = re.compile(r"^[a-zA-Z]{2,3}(?:-[a-zA-Z0-9]{2,8})*$")
_SCRIPT_RANGES: tuple[tuple[str, tuple[tuple[int, int], ...]], ...] = (
    ("Han", ((0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xF900, 0xFAFF))),
    ("Hiragana", ((0x3040, 0x309F),)),
    ("Katakana", ((0x30A0, 0x30FF), (0x31F0, 0x31FF))),
    ("Hangul", ((0x1100, 0x11FF), (0x3130, 0x318F), (0xAC00, 0xD7AF))),
    ("Cyrillic", ((0x0400, 0x052F),)),
    ("Arabic", ((0x0600, 0x06FF), (0x0750, 0x077F), (0x08A0, 0x08FF))),
    ("Hebrew", ((0x0590, 0x05FF),)),
    ("Devanagari", ((0x0900, 0x097F),)),
    ("Bengali", ((0x0980, 0x09FF),)),
    ("Gurmukhi", ((0x0A00, 0x0A7F),)),
    ("Gujarati", ((0x0A80, 0x0AFF),)),
    ("Tamil", ((0x0B80, 0x0BFF),)),
    ("Telugu", ((0x0C00, 0x0C7F),)),
    ("Kannada", ((0x0C80, 0x0CFF),)),
    ("Malayalam", ((0x0D00, 0x0D7F),)),
    ("Thai", ((0x0E00, 0x0E7F),)),
    ("Lao", ((0x0E80, 0x0EFF),)),
    ("Georgian", ((0x10A0, 0x10FF),)),
    ("Armenian", ((0x0530, 0x058F),)),
    ("Greek", ((0x0370, 0x03FF),)),
    ("Latin", ((0x0041, 0x005A), (0x0061, 0x007A), (0x00C0, 0x024F))),
)


class ScriptShare(BaseModel):
    model_config = ConfigDict(extra="forbid")

    script: str
    character_count: int = Field(ge=1)
    share: float = Field(gt=0, le=1)


class LanguageProfile(BaseModel):
    """Auditable language decision attached to an immutable source."""

    model_config = ConfigDict(extra="forbid")

    primary_language: str
    decision_source: str
    confidence: float = Field(ge=0, le=1)
    declared_languages: list[str] = Field(default_factory=list)
    scripts: list[ScriptShare] = Field(default_factory=list)
    multilingual: bool = False
    target_language: str | None = None
    translation_required: bool = False
    translation_policy: str = (
        "preserve_original_translate_selected_evidence_then_audit_claim_fidelity"
    )
    warnings: list[str] = Field(default_factory=list)


def normalize_language_tag(value: str) -> str | None:
    candidate = value.strip().replace("_", "-")
    if not candidate or not _LANGUAGE_TAG.fullmatch(candidate):
        return None
    parts = candidate.split("-")
    return "-".join(
        [parts[0].lower()]
        + [
            part.upper() if len(part) == 2 or part.isdigit() else part.title()
            for part in parts[1:]
        ]
    )


def _script(character: str) -> str | None:
    point = ord(character)
    for script, ranges in _SCRIPT_RANGES:
        if any(start <= point <= end for start, end in ranges):
            return script
    if unicodedata.category(character).startswith("L"):
        return "Other"
    return None


def _inferred_language(counts: Counter[str]) -> tuple[str, float]:
    total = sum(counts.values())
    if not total:
        return "und", 0.0
    han = counts["Han"]
    kana = counts["Hiragana"] + counts["Katakana"]
    hangul = counts["Hangul"]
    if kana and kana / total >= 0.03:
        return "ja", min(0.98, 0.70 + kana / total)
    if hangul and hangul / total >= 0.03:
        return "ko", min(0.98, 0.70 + hangul / total)
    if han and han / total >= 0.20:
        return "zh", min(0.92, 0.62 + han / total * 0.30)
    dominant, dominant_count = counts.most_common(1)[0]
    return f"und-{dominant}", min(0.80, dominant_count / total)


def _language_base(value: str | None) -> str | None:
    if not value:
        return None
    return value.split("-", 1)[0].casefold()


def profile_language(
    text: str,
    *,
    declared_languages: list[str] | tuple[str, ...] = (),
    target_language: str | None = None,
) -> LanguageProfile:
    normalized_declared: list[str] = []
    warnings: list[str] = []
    for value in declared_languages:
        normalized = normalize_language_tag(value)
        if normalized and normalized not in normalized_declared:
            normalized_declared.append(normalized)
        elif value.strip():
            warnings.append(f"invalid_language_declaration:{value[:40]}")

    counts = Counter(filter(None, (_script(character) for character in text)))
    total = sum(counts.values())
    scripts = [
        ScriptShare(script=script, character_count=count, share=count / total)
        for script, count in counts.most_common()
        if count / total >= 0.01
    ] if total else []
    inferred, inferred_confidence = _inferred_language(counts)
    if normalized_declared:
        primary = normalized_declared[0]
        decision_source = "source_declaration"
        confidence = 0.96
        if inferred.startswith(("ja", "ko", "zh")) and _language_base(primary) != inferred:
            warnings.append(
                f"declared_language_script_conflict:{primary}:{inferred}"
            )
            confidence = 0.72
    else:
        primary = inferred
        decision_source = "unicode_script_inference"
        confidence = inferred_confidence
        if primary.startswith("und"):
            warnings.append("language_requires_classifier_or_model_resolution")

    substantial_scripts = [item for item in scripts if item.share >= 0.15]
    multilingual = len(substantial_scripts) > 1 and not (
        {item.script for item in substantial_scripts}
        <= {"Han", "Hiragana", "Katakana"}
    )
    normalized_target = normalize_language_tag(target_language or "")
    primary_base = _language_base(primary)
    target_base = _language_base(normalized_target)
    translation_required = bool(
        normalized_target
        and primary_base
        and primary_base != "und"
        and primary_base != target_base
    )
    if primary.startswith("und-") and normalized_target:
        translation_required = True

    return LanguageProfile(
        primary_language=primary,
        decision_source=decision_source,
        confidence=confidence,
        declared_languages=normalized_declared,
        scripts=scripts,
        multilingual=multilingual,
        target_language=normalized_target,
        translation_required=translation_required,
        warnings=warnings,
    )
