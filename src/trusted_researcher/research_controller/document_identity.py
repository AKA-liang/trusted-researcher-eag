"""Verify that acquired files are the requested document type and latest offered version."""

from __future__ import annotations

import re

from .contracts import DocumentIdentityAudit, EvidenceSource, NavigationLead, ResearchRunSpec


_ANNUAL_QUESTION = re.compile(
    r"annual\s+report|\u5e74\u5ea6\u62a5\u544a|\u5e74\u5ea6\u5831\u544a|\u5e74\u62a5|\u5e74\u5831",
    re.IGNORECASE,
)
_ANNUAL_DOCUMENT = _ANNUAL_QUESTION
_PROSPECTUS_QUESTION = re.compile(
    r"prospectus|registration\s+statement|ipo\s+filing|招股(?:说明书|意向书|文件)?|"
    r"首次公开发行(?:股票)?(?:并.*上市)?(?:申请)?文件",
    re.IGNORECASE,
)
_PROSPECTUS_DOCUMENT = re.compile(
    r"prospectus|registration\s+statement|招股(?:说明书|意向书)|首次公开发行股票",
    re.IGNORECASE,
)
_REGULATORY_QUESTION = re.compile(
    r"regulatory\s+filing|exchange\s+filing|regulatory\s+document|监管文件|监管披露|"
    r"交易所(?:公告|文件)|注册批复|审核问询",
    re.IGNORECASE,
)
_REGULATORY_DOCUMENT = re.compile(
    r"regulatory\s+filing|exchange\s+filing|监管|交易所|证监会|注册批复|审核问询|"
    r"发行结果公告|上市公告",
    re.IGNORECASE,
)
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
    if _ANNUAL_QUESTION.search(spec.question):
        required_document_type = "annual_report"
        document_pattern = _ANNUAL_DOCUMENT
        require_document_file = True
    elif _PROSPECTUS_QUESTION.search(spec.question):
        required_document_type = "prospectus_or_regulatory_filing"
        document_pattern = re.compile(
            rf"(?:{_PROSPECTUS_DOCUMENT.pattern})|(?:{_REGULATORY_DOCUMENT.pattern})",
            re.IGNORECASE,
        )
        require_document_file = False
    elif _REGULATORY_QUESTION.search(spec.question):
        required_document_type = "regulatory_filing"
        document_pattern = _REGULATORY_DOCUMENT
        require_document_file = False
    else:
        return DocumentIdentityAudit()

    explicit_year = (
        _explicit_annual_year(spec.question) if required_document_type == "annual_report" else None
    )
    official_required = (
        "\u5b98\u65b9" in spec.question
        or "official" in spec.question.casefold()
        or required_document_type != "annual_report"
    )
    configured_identity_terms = tuple(
        term.casefold() for term in spec.required_document_identity_terms if term.strip()
    )
    identity_terms = configured_identity_terms
    if required_document_type != "annual_report":
        obligation_match = (
            _PROSPECTUS_QUESTION.search(spec.question)
            or _REGULATORY_QUESTION.search(spec.question)
        )
        if obligation_match is not None:
            before = spec.question[
                max(0, obligation_match.start() - 180) : obligation_match.start()
            ].casefold()
            after = spec.question[
                obligation_match.end() : obligation_match.end() + 180
            ].casefold()
            preceding = [
                (len(before) - before.rfind(term) - len(term), term)
                for term in configured_identity_terms
                if term in before
            ]
            following = [
                (after.find(term), term)
                for term in configured_identity_terms
                if term in after
            ]
            nearest = sorted(preceding or following)
            local_terms = (nearest[0][1],) if nearest else ()
            if local_terms:
                identity_terms = local_terms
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
        if require_document_file and not is_document_file:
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
        document_match = document_pattern.search(head)
        interim_match = _INTERIM_DOCUMENT.search(head)
        valid_document = bool(document_match)
        if required_document_type == "annual_report":
            valid_document = bool(
                document_match
                and (interim_match is None or document_match.start() < interim_match.start())
            )
        if valid_document:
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
        required_document_type=required_document_type,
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
