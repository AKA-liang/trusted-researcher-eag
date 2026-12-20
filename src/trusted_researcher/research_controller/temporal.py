"""Deterministic temporal obligations for named milestones and exact events."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date


_ZH_MILESTONE = re.compile(
    r"(?P<entity>[\u3400-\u9fffA-Za-z0-9._-]{1,40}?)?"
    r"第\s*(?P<number>\d[\d,，\s]*)\s*(?P<unit>台|个|家|套|辆|架|部|名|位|次|件)"
)
_EN_MILESTONE = re.compile(
    r"(?P<number>\d[\d,\s]*)(?:st|nd|rd|th)?\s+"
    r"(?P<unit>unit|units|robot|robots|vehicle|vehicles|customer|customers)\b",
    re.IGNORECASE,
)
_LATEST_MARKERS = ("最新", "当前", "现状", "进展", "截至", "latest", "current", "as of", "recent")
_MILESTONE_SEQUENCE = re.compile(
    r"\d[\d,，\s]*(?:(?:→|->|⇒|\u81f3)\s*\d[\d,，\s]*)+"
)


def _compact(value: str) -> str:
    return re.sub(r"[\s,，]", "", value).casefold()


@dataclass(frozen=True, slots=True)
class TemporalRequirement:
    target_terms: tuple[str, ...] = ()
    target_number: int | None = None
    unit: str | None = None
    entity: str | None = None

    @property
    def active(self) -> bool:
        return bool(self.target_terms)


def derive_temporal_requirement(
    question: str,
    explicit_terms: list[str] | tuple[str, ...] = (),
) -> TemporalRequirement:
    """Extract only strong milestone patterns; arbitrary numbers are not made hard gates."""

    match = _ZH_MILESTONE.search(question)
    if match:
        number_text = _compact(match.group("number"))
        number = int(number_text)
        unit = match.group("unit")
        entity = (match.group("entity") or "").strip() or None
        phrase = f"第{number}{unit}"
        terms = [phrase, f"{number}{unit}"]
        terms.extend(explicit_terms)
        return TemporalRequirement(
            target_terms=tuple(dict.fromkeys(term for term in terms if term.strip())),
            target_number=number,
            unit=unit,
            entity=entity,
        )
    match = _EN_MILESTONE.search(question)
    if match:
        number = int(_compact(match.group("number")))
        unit = match.group("unit").lower()
        terms = [f"{number} {unit}", *explicit_terms]
        return TemporalRequirement(
            target_terms=tuple(dict.fromkeys(term for term in terms if term.strip())),
            target_number=number,
            unit=unit,
        )
    terms = tuple(dict.fromkeys(term.strip() for term in explicit_terms if term.strip()))
    return TemporalRequirement(target_terms=terms)


def text_matches_target(text: str, requirement: TemporalRequirement) -> bool:
    if not requirement.active:
        return False
    compact_text = _compact(text)
    if requirement.target_number is not None and requirement.unit:
        number = re.escape(str(requirement.target_number))
        unit = re.escape(_compact(requirement.unit))
        # Numeric boundaries are mandatory: ``5000台`` must never match the
        # suffix of ``15000台`` or the prefix of ``50000台``.
        return bool(
            re.search(
                rf"(?<!\d)(?:\u7b2c)?{number}(?!\d){unit}",
                compact_text,
            )
        )
    return any(_compact(term) in compact_text for term in requirement.target_terms)


def latest_query_text(requirement: TemporalRequirement, as_of: date) -> str:
    subject = requirement.entity or "该主题"
    unit = requirement.unit or "里程碑"
    return f"{subject} 最新进展 最新{unit}里程碑 截至 {as_of.isoformat()}"


def query_checks_latest(text: str) -> bool:
    lowered = text.casefold()
    return any(marker in lowered for marker in _LATEST_MARKERS)


def newer_milestones(texts: list[str], requirement: TemporalRequirement) -> list[int]:
    """Find larger same-unit milestone numbers without treating unrelated numbers as events."""

    if requirement.target_number is None or requirement.unit is None:
        return []
    values: set[int] = set()
    if requirement.unit in {"unit", "units", "robot", "robots", "vehicle", "vehicles", "customer", "customers"}:
        pattern = _EN_MILESTONE
    else:
        pattern = _ZH_MILESTONE
    for text in texts:
        for match in pattern.finditer(text):
            value = int(_compact(match.group("number")))
            matched_unit = match.group("unit").lower()
            if matched_unit.rstrip("s") != requirement.unit.lower().rstrip("s"):
                continue
            if value > requirement.target_number:
                values.add(value)
    return sorted(values)


def hypothesized_milestones(question: str, requirement: TemporalRequirement) -> list[int]:
    """Extract milestone hypotheses to test, without assuming they are real events."""

    values: set[int] = set()
    if requirement.target_number is not None:
        values.add(requirement.target_number)
    for match in _ZH_MILESTONE.finditer(question):
        values.add(int(_compact(match.group("number"))))
    for match in _EN_MILESTONE.finditer(question):
        values.add(int(_compact(match.group("number"))))
    # A bare numeric range is commonly a forecast horizon (for example
    # "12—36 months"), price range, or budget. It is not a milestone chain.
    # Only expand arrow/sequence shorthand after an explicit typed milestone
    # has established the entity and unit.
    if requirement.target_number is not None and requirement.unit is not None:
        for sequence in _MILESTONE_SEQUENCE.findall(question):
            for value in re.findall(r"\d[\d,，\s]*", sequence):
                compact = _compact(value)
                if compact:
                    values.add(int(compact))
    return sorted(values)


def observed_milestones(
    texts: list[str], requirement: TemporalRequirement
) -> list[int]:
    """Return same-unit milestone events actually present in replayable text."""

    if requirement.unit is None:
        return []
    pattern = (
        _EN_MILESTONE
        if requirement.unit
        in {"unit", "units", "robot", "robots", "vehicle", "vehicles", "customer", "customers"}
        else _ZH_MILESTONE
    )
    values: set[int] = set()
    for text in texts:
        for match in pattern.finditer(text):
            matched_unit = match.group("unit").lower()
            if matched_unit.rstrip("s") != requirement.unit.lower().rstrip("s"):
                continue
            values.add(int(_compact(match.group("number"))))
    return sorted(values)
