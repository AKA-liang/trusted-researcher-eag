"""Verify that acquired files are the requested document type and latest offered version."""

from __future__ import annotations

import re

from .contracts import DocumentIdentityAudit, EvidenceSource, NavigationLead, ResearchRunSpec


_ANNUAL_QUESTION = re.compile(
    r"annual\s+report|\u5e74\u5ea6\u62a5\u544a|\u5e74\u5ea6\u5831\u544a|\u5e74\u62a5|\u5e74\u5831",
    re.IGNORECASE,
)
_ANNUAL_DOCUMENT = _ANNUAL_QUESTION
_INTERIM_DOCUMENT = re.compile(
    r"interim|six\s+months|\u4e2d\u671f|\u516d\u4e2a\u6708|\u516d\u500b\u6708|\u4e2d\u671f\u4e1a\u7ee9|\u4e2d\u671f\u696d\u7e3e",
    re.IGNORECASE,
)
_YEAR = re.compile(r"(?<!\d)(20\d{2})(?!\d)")
_FORWARD_LOOKING = re.compile(
    r"forecast|target|plan(?:ned)?|expect(?:ed|s)?|outlook|guidance|will\b|"
    r"\u76ee\u6807|\u8ba1\u5212|\u898f\u5283|\u89c4\u5212|\u9884\u8ba1|\u9810\u8a08|"
    r"\u5c55\u671b|\u5c06|\u5c07|\u529b\u4e89|\u9884\u671f|\u9810\u671f",
    re.IGNORECASE,
)


def _explicit_annual_year(question: str) -> int | None:
    if "\u6700\u65b0" in question or "latest" in question.casefold():
        return None
    for match in _ANNUAL_QUESTION.finditer(question):
        window = question[max(0, match.start() - 12) : match.end() + 12]
        years = _YEAR.findall(window)
        if years:
            return int(years[-1])
    return None


def _year_near_annual_label(value: str) -> int | None:
    normalized = re.sub(r"(?<=\d)\s+(?=\d)", "", value)
    annual_matches = list(_ANNUAL_DOCUMENT.finditer(normalized))
    year_matches = list(_YEAR.finditer(normalized))
    if not annual_matches or not year_matches:
        return None
    annual = annual_matches[0]
    nearest = min(
        year_matches,
        key=lambda item: min(abs(item.start() - annual.end()), abs(annual.start() - item.end())),
    )
    return int(nearest.group(0))


def _on_subject_domain(source: EvidenceSource, subject_domains: list[str]) -> bool:
    return any(
        source.registrable_domain == domain
        or source.registrable_domain.endswith(f".{domain}")
        for domain in subject_domains
    )


def build_document_identity_audit(
    *,
    spec: ResearchRunSpec,
    evidence_sources: list[EvidenceSource],
    block_texts_by_url: dict[str, list[str]],
    navigation_leads: list[NavigationLead],
) -> DocumentIdentityAudit:
    if not _ANNUAL_QUESTION.search(spec.question):
        return DocumentIdentityAudit()

    explicit_year = _explicit_annual_year(spec.question)
    official_required = "\u5b98\u65b9" in spec.question or "official" in spec.question.casefold()
    identity_terms = tuple(
        term.casefold() for term in spec.required_document_identity_terms if term.strip()
    )
    offered_years = sorted(
        {
            lead.document_year
            for lead in navigation_leads
            if lead.relation == "annual_report" and lead.document_year is not None
        }
    )
    latest_offered = max(offered_years) if offered_years else None
    year_by_url = {
        lead.url: lead.document_year
        for lead in navigation_leads
        if lead.relation == "annual_report" and lead.document_year is not None
    }
    matching_urls: list[str] = []
    matching_years: set[int] = set()
    rejected_urls: list[str] = []
    for source in evidence_sources:
        if source.status != "fetched" or source.replayable_block_count <= 0:
            continue
        url = source.requested_url
        is_document_file = (
            source.content_type == "application/pdf"
            or (source.content_type or "").startswith(
                "application/vnd.openxmlformats-officedocument"
            )
            or url.casefold().split("?", 1)[0].endswith(
                (".pdf", ".docx", ".xlsx", ".pptx", ".docm", ".xlsm", ".pptm")
            )
        )
        if not is_document_file:
            continue
        head = "\n".join(block_texts_by_url.get(url, [])[:60])
        identity_text = f"{source.document_identity_label or ''}\n{head}".casefold()
        if (
            official_required
            and spec.subject_domains
            and not _on_subject_domain(source, spec.subject_domains)
        ):
            rejected_urls.append(url)
            continue
        if identity_terms and not any(term in identity_text for term in identity_terms):
            rejected_urls.append(url)
            continue
        annual_match = _ANNUAL_DOCUMENT.search(head)
        interim_match = _INTERIM_DOCUMENT.search(head)
        if annual_match and (interim_match is None or annual_match.start() < interim_match.start()):
            matching_urls.append(url)
            linked_year = source.document_year or year_by_url.get(url)
            if linked_year is not None:
                matching_years.add(linked_year)
            else:
                report_year = _year_near_annual_label(head[:5000])
                if report_year is not None:
                    matching_years.add(report_year)
        else:
            rejected_urls.append(url)

    required_acquired = bool(matching_urls)
    if latest_offered is None and matching_years:
        latest_offered = max(matching_years)
    expected_year = explicit_year or latest_offered
    latest_acquired = required_acquired and (
        expected_year is None or expected_year in matching_years
    )
    future_references: set[int] = set()
    forward_looking: set[int] = set()
    for url in matching_urls:
        for block in block_texts_by_url.get(url, []):
            years = {int(value) for value in _YEAR.findall(block)}
            future_years = {year for year in years if year > spec.as_of.year}
            if not future_years:
                continue
            future_references.update(future_years)
            if _FORWARD_LOOKING.search(block):
                forward_looking.update(future_years)
    return DocumentIdentityAudit(
        required_document_type="annual_report",
        explicitly_required_year=explicit_year,
        latest_offered_year=latest_offered,
        acquired_matching_urls=sorted(matching_urls),
        acquired_matching_years=sorted(matching_years),
        future_reference_years=sorted(future_references),
        forward_looking_years=sorted(forward_looking),
        rejected_mismatched_urls=sorted(rejected_urls),
        required_document_acquired=required_acquired,
        latest_document_acquired=latest_acquired,
    )
