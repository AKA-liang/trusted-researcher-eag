"""Replayable SZSE and BSE official search request contracts.

The public pages on both exchanges are JavaScript clients for same-origin
endpoints.  This module keeps the exact HTTP method, parameters, pagination,
detail hops, and final document URLs as data.  Network execution remains in
the guarded acquisition transport:

* SZSE endpoints do not require a login or a cookie bootstrap.
* BSE endpoints do not require a login, but the entry page currently issues a
  short-lived ``C3VK`` WAF cookie on a 302/self-redirect.  A caller must GET
  ``bootstrap_url`` and reuse the scoped cookie jar before sending the POST.
* No endpoint here relaxes DNS/SSRF validation or robots policy.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import json
import re
from typing import Any, Literal
from urllib.parse import urlencode, urljoin


SZSE_ORIGIN = "https://www.szse.cn"
SZSE_REPORT_ORIGIN = "https://reportdocs.static.szse.cn"
SZSE_DISCLOSURE_ORIGIN = "https://disc.static.szse.cn"
BSE_ORIGIN = "https://www.bse.cn"

_JSONP = re.compile(r"^[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*\((.*)\)\s*;?\s*$", re.DOTALL)


class MainlandExchangeConnectorError(RuntimeError):
    """An official endpoint returned a payload that cannot be replayed safely."""


@dataclass(frozen=True, slots=True)
class ExchangeRequest:
    """Serializable request specification for the guarded HTTP transport."""

    method: Literal["GET", "POST"]
    url: str
    headers: tuple[tuple[str, str], ...] = ()
    form: tuple[tuple[str, str], ...] = ()
    json_body: dict[str, Any] | None = None
    bootstrap_url: str | None = None


@dataclass(frozen=True, slots=True)
class ExchangeDocument:
    title: str
    published_at: str
    document_url: str
    file_format: str
    source_section: str
    company_code: str = ""
    company_name: str = ""
    document_id: str = ""


@dataclass(frozen=True, slots=True)
class ExchangeSearchPage:
    rows: tuple[dict[str, Any], ...]
    page_index: int
    page_size: int
    total_elements: int
    total_pages: int
    documents: tuple[ExchangeDocument, ...] = ()

    @property
    def has_next(self) -> bool:
        return self.page_index + 1 < self.total_pages


@dataclass(frozen=True, slots=True)
class SZSEProjectDetail:
    project_id: int
    company_name: str
    stock_code: str
    status: str
    updated_at: str
    raw: dict[str, Any]
    documents: tuple[ExchangeDocument, ...]


@dataclass(frozen=True, slots=True)
class BSEProjectDetail:
    project_id: int
    company_name: str
    stock_code: str
    status: str
    raw: dict[str, Any]
    documents: tuple[ExchangeDocument, ...]


def _require_nonempty(value: str, name: str, *, maximum: int = 100) -> str:
    normalized = " ".join(value.split())
    if not normalized or len(normalized) > maximum:
        raise ValueError(f"{name} must contain 1 to {maximum} characters")
    return normalized


def _require_page(page: int, page_size: int, *, zero_based: bool) -> None:
    minimum = 0 if zero_based else 1
    if page < minimum:
        raise ValueError(f"page must be >= {minimum}")
    if not 1 <= page_size <= 100:
        raise ValueError("page_size must be between 1 and 100")


def _get_headers(referer: str) -> tuple[tuple[str, str], ...]:
    return (
        ("Referer", referer),
        ("Accept", "application/json,text/javascript,*/*;q=0.1"),
    )


def _post_headers(referer: str, content_type: str) -> tuple[tuple[str, str], ...]:
    return (
        ("Referer", referer),
        ("Accept", "application/json,text/javascript,*/*;q=0.1"),
        ("Content-Type", content_type),
        ("X-Requested-With", "XMLHttpRequest"),
    )


def build_szse_project_search_request(
    keyword: str,
    *,
    page_index: int = 0,
    page_size: int = 10,
    business_type: int = 1,
    board_code: str = "",
    start_date: date | None = None,
    end_date: date | None = None,
    status: str = "",
    stage: str = "",
) -> ExchangeRequest:
    """Build the official SZSE issuance/listing project GET request."""

    keyword = _require_nonempty(keyword, "keyword")
    _require_page(page_index, page_size, zero_based=True)
    if business_type not in {1, 2, 3, 5}:
        raise ValueError("business_type must be one of 1, 2, 3, or 5")
    if start_date and end_date and start_date > end_date:
        raise ValueError("start_date must not be after end_date")
    params = {
        "keywords": keyword,
        "bizType": str(business_type),
        "pageIndex": str(page_index),
        "pageSize": str(page_size),
        "boardCode": board_code,
        "startDate": start_date.isoformat() if start_date else "",
        "endDate": end_date.isoformat() if end_date else "",
        "status": status,
        "stage": stage,
    }
    referer = f"{SZSE_ORIGIN}/listing/projectdynamic/ipo/index.html"
    return ExchangeRequest(
        method="GET",
        url=f"{SZSE_ORIGIN}/api/ras/projectrends/query?{urlencode(params)}",
        headers=_get_headers(referer),
    )


def parse_szse_project_search(body: bytes) -> ExchangeSearchPage:
    payload = _json_object(body, "SZSE project search")
    rows = _object_rows(payload.get("data"), "SZSE project search data")
    return ExchangeSearchPage(
        rows=tuple(rows),
        page_index=_integer(payload.get("pageIndex", 0), "pageIndex"),
        page_size=_integer(payload.get("pageSize", len(rows)), "pageSize"),
        total_elements=_integer(payload.get("totalSize", len(rows)), "totalSize"),
        total_pages=_integer(payload.get("totalPage", 1 if rows else 0), "totalPage"),
    )


def build_szse_project_detail_request(project_id: int) -> ExchangeRequest:
    if project_id <= 0:
        raise ValueError("project_id must be positive")
    referer = (
        f"{SZSE_ORIGIN}/listing/projectdynamic/ipo/detail/index.html?"
        f"{urlencode({'id': str(project_id)})}"
    )
    return ExchangeRequest(
        method="GET",
        url=f"{SZSE_ORIGIN}/api/ras/projectrends/details?{urlencode({'id': str(project_id)})}",
        headers=_get_headers(referer),
    )


_SZSE_ATTACHMENT_SECTIONS = (
    "disclosureMaterials",
    "enquiryResponseAttachment",
    "meetingConclusionAttachment",
    "terminationNoticeAttachment",
    "registrationResultAttachment",
    "cashReorganizationResultAttachment",
    "ntbListedResultAttachment",
)


def parse_szse_project_detail(body: bytes) -> SZSEProjectDetail:
    payload = _json_object(body, "SZSE project detail")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise MainlandExchangeConnectorError("SZSE project detail data is not an object")
    documents: list[ExchangeDocument] = []
    seen: set[str] = set()
    for section in _SZSE_ATTACHMENT_SECTIONS:
        rows = data.get(section, [])
        if not isinstance(rows, list):
            continue
        for row in rows:
            document = _szse_document(row, section)
            if document is not None and document.document_url not in seen:
                seen.add(document.document_url)
                documents.append(document)
    documents.sort(key=lambda item: (item.published_at, item.document_id), reverse=True)
    return SZSEProjectDetail(
        project_id=_integer(data.get("prjid"), "prjid"),
        company_name=str(data.get("cmpnm", "")).strip(),
        stock_code=str(data.get("cmpcode", "")).strip(),
        status=str(data.get("prjst", "")).strip(),
        updated_at=str(data.get("updtdt", "")).strip(),
        raw=data,
        documents=tuple(documents),
    )


def _szse_document(row: object, section: str) -> ExchangeDocument | None:
    if not isinstance(row, dict):
        return None
    path = str(row.get("dfpth", "")).strip()
    if not path:
        return None
    title = str(
        row.get("dftitle") or row.get("displayName") or row.get("dfnm") or row.get("configFileName") or ""
    ).strip()
    return ExchangeDocument(
        title=title,
        published_at=str(row.get("ddtime") or row.get("ddt") or "").strip(),
        document_url=urljoin(f"{SZSE_REPORT_ORIGIN}/", path),
        file_format=str(row.get("dfext") or "").strip().lower(),
        source_section=section,
        company_code=str(row.get("cmpcode") or "").strip(),
        company_name=str(row.get("cmpnm") or row.get("cmpsnm") or "").strip(),
        document_id=str(row.get("dfid") or "").strip(),
    )


def build_szse_announcement_request(
    security_code: str,
    *,
    page_number: int = 1,
    page_size: int = 50,
) -> ExchangeRequest:
    """Build the public SZSE listed-company announcement POST."""

    code = security_code.strip()
    if not re.fullmatch(r"\d{6}", code):
        raise ValueError("security_code must be six digits")
    _require_page(page_number, page_size, zero_based=False)
    referer = (
        f"{SZSE_ORIGIN}/disclosure/listed/notice/index.html?"
        f"{urlencode({'stock': code})}"
    )
    return ExchangeRequest(
        method="POST",
        url=f"{SZSE_ORIGIN}/api/disc/announcement/annList",
        headers=_post_headers(referer, "application/json"),
        json_body={
            "pageSize": page_size,
            "pageNum": page_number,
            "stock": [code],
            "channelCode": ["listedNotice_disc"],
        },
    )


def parse_szse_announcements(
    body: bytes,
    *,
    page_number: int = 1,
    page_size: int = 50,
) -> ExchangeSearchPage:
    payload = _json_object(body, "SZSE announcement search")
    rows = _object_rows(payload.get("data"), "SZSE announcement data")
    total = _integer(payload.get("announceCount", len(rows)), "announceCount")
    documents: list[ExchangeDocument] = []
    for row in rows:
        path = str(row.get("attachPath", "")).strip()
        if not path:
            continue
        documents.append(
            ExchangeDocument(
                title=str(row.get("title", "")).strip(),
                published_at=str(row.get("publishTime", "")).strip(),
                document_url=urljoin(f"{SZSE_DISCLOSURE_ORIGIN}/download/", path.lstrip("/")),
                file_format=str(row.get("attachFormat", "")).strip().lower(),
                source_section="company_announcements",
                company_code=_first_text(row.get("secCode")),
                company_name=_first_text(row.get("secName")),
                document_id=str(row.get("annId") or row.get("id") or "").strip(),
            )
        )
    total_pages = (total + page_size - 1) // page_size if total else 0
    return ExchangeSearchPage(
        rows=tuple(rows),
        page_index=page_number - 1,
        page_size=page_size,
        total_elements=total,
        total_pages=total_pages,
        documents=tuple(documents),
    )


_BSE_PROJECT_FIELDS = (
    "id",
    "stockCode",
    "stockName",
    "companyName",
    "status",
    "registerAddress",
    "sponsorOrg",
    "appraisalOrg",
    "lawyerOrg",
    "accountingOrg",
    "updateDate",
    "receiveDate",
    "operatingTime",
)
_BSE_DISCLOSURE_FIELDS = (
    "companyCd",
    "xxfcbj",
    "companyName",
    "disclosureTitle",
    "disclosureCode",
    "disclosurePostTitle",
    "destFilePath",
    "publishDate",
    "fileExt",
)


def build_bse_project_search_request(
    keyword: str,
    *,
    page_index: int = 0,
    company_code: str = "",
) -> ExchangeRequest:
    keyword = " ".join(keyword.split())
    company_code = company_code.strip()
    if len(keyword) > 100:
        raise ValueError("keyword must contain at most 100 characters")
    if company_code and not re.fullmatch(r"\d{6}", company_code):
        raise ValueError("company_code must be six digits")
    if not keyword and not company_code:
        raise ValueError("keyword or company_code is required")
    if page_index < 0:
        raise ValueError("page_index must be non-negative")
    form: list[tuple[str, str]] = [
        ("statetypes[]", ""),
        ("page", str(page_index)),
        ("companyCode", company_code),
        ("isNewThree", "1"),
        ("sortfield", "updateDate"),
        ("sorttype", "desc"),
        ("keyword", keyword),
    ]
    form.extend(("needFields[]", field) for field in _BSE_PROJECT_FIELDS)
    entry = f"{BSE_ORIGIN}/audit/project_news.html"
    return ExchangeRequest(
        method="POST",
        url=f"{BSE_ORIGIN}/projectNewsController/infoResult.do?callback=callback",
        headers=_post_headers(entry, "application/x-www-form-urlencoded; charset=UTF-8"),
        form=tuple(form),
        bootstrap_url=entry,
    )


def parse_bse_project_search(body: bytes) -> ExchangeSearchPage:
    payload = _bse_first_object(body, "BSE project search")
    page = payload.get("listInfo")
    if not isinstance(page, dict):
        raise MainlandExchangeConnectorError("BSE project search listInfo is not an object")
    rows = _object_rows(page.get("content"), "BSE project search content")
    return ExchangeSearchPage(
        rows=tuple(rows),
        page_index=_integer(page.get("number", 0), "number"),
        page_size=_integer(page.get("size", len(rows)), "size"),
        total_elements=_integer(page.get("totalElements", len(rows)), "totalElements"),
        total_pages=_integer(page.get("totalPages", 1 if rows else 0), "totalPages"),
    )


def build_bse_project_detail_request(project_id: int) -> ExchangeRequest:
    if project_id <= 0:
        raise ValueError("project_id must be positive")
    entry = (
        f"{BSE_ORIGIN}/audit/project_news_detail.html?"
        f"{urlencode({'id': str(project_id)})}"
    )
    return ExchangeRequest(
        method="POST",
        url=(
            f"{BSE_ORIGIN}/projectNewsController/infoDetailResult.do?"
            f"{urlencode({'id': str(project_id), 'callback': 'callback'})}"
        ),
        headers=_post_headers(entry, "application/x-www-form-urlencoded; charset=UTF-8"),
        form=(("id", str(project_id)),),
        bootstrap_url=entry,
    )


def parse_bse_project_detail(body: bytes) -> BSEProjectDetail:
    data = _bse_first_object(body, "BSE project detail")
    project = data.get("projectNews")
    if not isinstance(project, dict):
        raise MainlandExchangeConnectorError("BSE project detail projectNews is not an object")
    documents = _collect_bse_documents(data, source_section="project_detail")
    return BSEProjectDetail(
        project_id=_integer(project.get("id"), "projectNews.id"),
        company_name=str(project.get("companyName", "")).strip(),
        stock_code=str(project.get("stockCode", "")).strip(),
        status=str(project.get("status", "")).strip(),
        raw=data,
        documents=documents,
    )


def build_bse_audit_disclosure_request(
    keyword: str,
    *,
    start_date: date,
    end_date: date,
    page_index: int = 0,
) -> ExchangeRequest:
    keyword = _require_nonempty(keyword, "keyword")
    if start_date > end_date:
        raise ValueError("start_date must not be after end_date")
    if page_index < 0:
        raise ValueError("page_index must be non-negative")
    form: list[tuple[str, str]] = [
        ("disclosureType", "9530"),
        ("disclosureTypes", ""),
        ("startTime", start_date.isoformat()),
        ("endTime", end_date.isoformat()),
        ("keyword", keyword),
    ]
    form.extend(("needFields[]", field) for field in _BSE_DISCLOSURE_FIELDS)
    form.extend(
        [
            ("sortfield", "xxssdq"),
            ("sorttype", "asc"),
            ("page", str(page_index)),
        ]
    )
    entry = f"{BSE_ORIGIN}/audit/audit_disclosure.html"
    return ExchangeRequest(
        method="POST",
        url=f"{BSE_ORIGIN}/disclosureInfoController/zoneInfoResult.do?callback=callback",
        headers=_post_headers(entry, "application/x-www-form-urlencoded; charset=UTF-8"),
        form=tuple(form),
        bootstrap_url=entry,
    )


def build_bse_announcement_request(
    security_code: str,
    *,
    page_index: int = 0,
    keyword: str = "",
) -> ExchangeRequest:
    code = security_code.strip()
    if not re.fullmatch(r"\d{6}", code):
        raise ValueError("security_code must be six digits")
    if page_index < 0:
        raise ValueError("page_index must be non-negative")
    form: list[tuple[str, str]] = [
        ("disclosureType[]", "5"),
        ("disclosureSubtype[]", ""),
        ("page", str(page_index)),
        ("companyCd", code),
        ("isNewThree", "1"),
        ("keyword", keyword.strip()),
        ("xxfcbj[]", "2"),
    ]
    form.extend(("needFields[]", field) for field in _BSE_DISCLOSURE_FIELDS)
    form.extend((("xxzrlx", ""), ("sortfield", "xxssdq"), ("sorttype", "asc")))
    entry = (
        f"{BSE_ORIGIN}/disclosure/announcement.html?"
        f"{urlencode({'companyCode': code})}"
    )
    return ExchangeRequest(
        method="POST",
        url=f"{BSE_ORIGIN}/disclosureInfoController/companyAnnouncement.do?callback=callback",
        headers=_post_headers(entry, "application/x-www-form-urlencoded; charset=UTF-8"),
        form=tuple(form),
        bootstrap_url=entry,
    )


def parse_bse_disclosures(body: bytes, *, source_section: str) -> ExchangeSearchPage:
    payload = _bse_first_object(body, "BSE disclosure search")
    page = payload.get("listInfo")
    if not isinstance(page, dict):
        raise MainlandExchangeConnectorError("BSE disclosure search listInfo is not an object")
    rows = _object_rows(page.get("content"), "BSE disclosure content")
    documents = tuple(
        document
        for row in rows
        if (document := _bse_document(row, source_section)) is not None
    )
    return ExchangeSearchPage(
        rows=tuple(rows),
        page_index=_integer(page.get("number", 0), "number"),
        page_size=_integer(page.get("size", len(rows)), "size"),
        total_elements=_integer(page.get("totalElements", len(rows)), "totalElements"),
        total_pages=_integer(page.get("totalPages", 1 if rows else 0), "totalPages"),
        documents=documents,
    )


def _collect_bse_documents(
    value: object,
    *,
    source_section: str,
) -> tuple[ExchangeDocument, ...]:
    documents: list[ExchangeDocument] = []
    seen: set[str] = set()

    def visit(node: object, path: str) -> None:
        if isinstance(node, dict):
            document = _bse_document(node, f"{source_section}:{path}".rstrip(":"))
            if document is not None and document.document_url not in seen:
                seen.add(document.document_url)
                documents.append(document)
            for key, nested in node.items():
                visit(nested, f"{path}.{key}".strip("."))
        elif isinstance(node, list):
            for nested in node:
                visit(nested, path)

    visit(value, "")
    documents.sort(key=lambda item: (item.published_at, item.document_id), reverse=True)
    return tuple(documents)


def _bse_document(row: object, source_section: str) -> ExchangeDocument | None:
    if not isinstance(row, dict):
        return None
    path = str(row.get("destFilePath", "")).strip()
    if not path:
        return None
    return ExchangeDocument(
        title=str(row.get("disclosureTitle") or row.get("disclosurePostTitle") or "").strip(),
        published_at=str(row.get("publishDate") or "").strip(),
        document_url=urljoin(f"{BSE_ORIGIN}/", path),
        file_format=str(row.get("fileExt") or "").strip().lower(),
        source_section=source_section,
        company_code=str(row.get("companyCd") or "").strip(),
        company_name=str(row.get("companyName") or "").strip(),
        document_id=str(row.get("disclosureCode") or "").strip(),
    )


def _json_object(body: bytes, label: str) -> dict[str, Any]:
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise MainlandExchangeConnectorError(f"{label} returned malformed JSON") from error
    if not isinstance(payload, dict):
        raise MainlandExchangeConnectorError(f"{label} returned a non-object payload")
    return payload


def _bse_first_object(body: bytes, label: str) -> dict[str, Any]:
    text = body.decode("utf-8-sig", errors="strict").strip()
    match = _JSONP.fullmatch(text)
    if match is not None:
        text = match.group(1)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as error:
        raise MainlandExchangeConnectorError(f"{label} returned malformed JSONP") from error
    if isinstance(payload, list) and payload and isinstance(payload[0], dict):
        return payload[0]
    if isinstance(payload, dict):
        return payload
    raise MainlandExchangeConnectorError(f"{label} returned no object result")


def _object_rows(value: object, label: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise MainlandExchangeConnectorError(f"{label} is not an object list")
    return value


def _integer(value: object, label: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError) as error:
        raise MainlandExchangeConnectorError(f"{label} is not an integer") from error


def _first_text(value: object) -> str:
    if isinstance(value, list) and value:
        return str(value[0]).strip()
    return str(value or "").strip()
