"""Authenticated OpenDART API requests with secret-safe replay metadata.

OpenDART requires ``crtfc_key`` as a query parameter.  The request builders in
this module keep the real URL in memory only; callers must use a
``SafeHTTPFetcher`` configured with ``sensitive_query_parameters={"crtfc_key"}``
so task traces and artifacts contain a redacted URL.
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal
from urllib.parse import urlencode

import httpx
from lxml import etree

from .http_fetcher import FetchFailure, FetchedPage, SafeHTTPFetcher


_API_ROOT = "https://opendart.fss.or.kr/api"
_KEY = re.compile(r"^[A-Za-z0-9]{40}$")
_CORP_CODE = re.compile(r"^[0-9]{8}$")
_RECEIPT_NO = re.compile(r"^[0-9]{14}$")
_REPORT_CODES = {"11011", "11012", "11013", "11014"}
_FS_DIVISIONS = {"CFS", "OFS"}
_ERROR_CODES = {
    "010": "unregistered_api_key",
    "011": "disabled_api_key",
    "012": "ip_not_authorized",
    "013": "no_data",
    "014": "file_not_found",
    "020": "rate_limit_exceeded",
    "021": "company_limit_exceeded",
    "100": "invalid_parameter",
    "101": "invalid_access",
    "800": "service_maintenance",
    "900": "upstream_undefined_error",
    "901": "expired_account_retention",
}


class OpenDartError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        upstream_status: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.upstream_status = upstream_status


@dataclass(frozen=True, slots=True)
class OpenDartRequest:
    url: str
    operation: str
    expected: Literal["json", "xml", "zip"]


@dataclass(frozen=True, slots=True)
class OpenDartArchiveEntry:
    filename: str
    body: bytes


@dataclass(frozen=True, slots=True)
class OpenDartCompany:
    corp_code: str
    corp_name: str
    corp_eng_name: str
    stock_code: str
    modify_date: str


def api_key_from_environment(environment: dict[str, str]) -> str | None:
    value = environment.get("OPENDART_API_KEY", "").strip()
    if not value:
        return None
    return _validate_key(value)


def _validate_key(value: str) -> str:
    if not _KEY.fullmatch(value):
        raise OpenDartError(
            "invalid_api_key_format",
            "OPENDART_API_KEY must be the 40-character key issued by OpenDART",
        )
    return value


def _validate_corp_code(value: str) -> str:
    if not _CORP_CODE.fullmatch(value):
        raise ValueError("corp_code must contain exactly 8 digits")
    return value


def _validate_receipt_no(value: str) -> str:
    if not _RECEIPT_NO.fullmatch(value):
        raise ValueError("rcept_no must contain exactly 14 digits")
    return value


def _request(
    operation: str,
    key: str,
    *,
    expected: Literal["json", "xml", "zip"],
    parameters: dict[str, str],
    suffix: str,
) -> OpenDartRequest:
    query = urlencode({"crtfc_key": _validate_key(key), **parameters})
    return OpenDartRequest(
        url=f"{_API_ROOT}/{suffix}?{query}",
        operation=operation,
        expected=expected,
    )


def build_corp_code_request(key: str) -> OpenDartRequest:
    return _request(
        "company_directory",
        key,
        expected="zip",
        parameters={},
        suffix="corpCode.xml",
    )


def build_disclosure_list_request(
    key: str,
    *,
    corp_code: str,
    start_date: date,
    end_date: date,
    page: int = 1,
    page_size: int = 100,
    final_reports_only: bool = False,
    response_format: Literal["json", "xml"] = "json",
) -> OpenDartRequest:
    if start_date > end_date:
        raise ValueError("start_date cannot be after end_date")
    if response_format not in {"json", "xml"}:
        raise ValueError("response_format must be json or xml")
    if page < 1:
        raise ValueError("page must be positive")
    if page_size < 1 or page_size > 100:
        raise ValueError("page_size must be between 1 and 100")
    return _request(
        "disclosure_list",
        key,
        expected=response_format,
        parameters={
            "corp_code": _validate_corp_code(corp_code),
            "bgn_de": start_date.strftime("%Y%m%d"),
            "end_de": end_date.strftime("%Y%m%d"),
            "last_reprt_at": "Y" if final_reports_only else "N",
            "sort": "date",
            "sort_mth": "desc",
            "page_no": str(page),
            "page_count": str(page_size),
        },
        suffix=f"list.{response_format}",
    )


def build_original_document_request(key: str, *, rcept_no: str) -> OpenDartRequest:
    return _request(
        "original_document",
        key,
        expected="zip",
        parameters={"rcept_no": _validate_receipt_no(rcept_no)},
        suffix="document.xml",
    )


def build_xbrl_request(
    key: str,
    *,
    rcept_no: str,
    report_code: str,
) -> OpenDartRequest:
    if report_code not in _REPORT_CODES:
        raise ValueError("report_code must be one of 11011, 11012, 11013, or 11014")
    return _request(
        "xbrl_original",
        key,
        expected="zip",
        parameters={
            "rcept_no": _validate_receipt_no(rcept_no),
            "reprt_code": report_code,
        },
        suffix="fnlttXbrl.xml",
    )


def build_financial_statement_request(
    key: str,
    *,
    corp_code: str,
    business_year: int,
    report_code: str,
    fs_division: str = "CFS",
    response_format: Literal["json", "xml"] = "json",
) -> OpenDartRequest:
    current_year = date.today().year
    if business_year < 1990 or business_year > current_year + 1:
        raise ValueError("business_year is outside the supported range")
    if report_code not in _REPORT_CODES:
        raise ValueError("report_code must be one of 11011, 11012, 11013, or 11014")
    fs_division = fs_division.upper()
    if fs_division not in _FS_DIVISIONS:
        raise ValueError("fs_division must be CFS or OFS")
    if response_format not in {"json", "xml"}:
        raise ValueError("response_format must be json or xml")
    return _request(
        "full_financial_statements",
        key,
        expected=response_format,
        parameters={
            "corp_code": _validate_corp_code(corp_code),
            "bsns_year": str(business_year),
            "reprt_code": report_code,
            "fs_div": fs_division,
        },
        suffix=f"fnlttSinglAcntAll.{response_format}",
    )


def _api_error(status: str, message: str) -> OpenDartError:
    return OpenDartError(
        _ERROR_CODES.get(status, "opendart_api_error"),
        f"OpenDART returned status {status}: {message[:300]}",
        upstream_status=status,
    )


def parse_json_response(body: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise OpenDartError(
            "invalid_json_response",
            "OpenDART returned an invalid JSON response",
        ) from error
    if not isinstance(payload, dict):
        raise OpenDartError(
            "invalid_json_response",
            "OpenDART JSON response must be an object",
        )
    status = str(payload.get("status", ""))
    if status and status != "000":
        raise _api_error(status, str(payload.get("message", "")))
    return payload


def parse_xml_response(body: bytes) -> dict[str, Any]:
    """Parse a normal OpenDART XML response without entities or network access."""

    try:
        root = etree.fromstring(
            body,
            parser=etree.XMLParser(
                resolve_entities=False,
                no_network=True,
                recover=False,
                huge_tree=False,
            ),
        )
    except etree.XMLSyntaxError as error:
        raise OpenDartError(
            "invalid_xml_response",
            "OpenDART returned an invalid XML response",
        ) from error
    status = (root.findtext(".//status") or "").strip()
    message = (root.findtext(".//message") or "").strip()
    if status and status != "000":
        raise _api_error(status, message)

    def value(element: etree._Element) -> Any:
        children = list(element)
        if not children:
            return (element.text or "").strip()
        output: dict[str, Any] = {}
        for child in children:
            item = value(child)
            if child.tag in output:
                existing = output[child.tag]
                if not isinstance(existing, list):
                    output[child.tag] = [existing]
                output[child.tag].append(item)
            else:
                output[child.tag] = item
        return output

    parsed = value(root)
    if not isinstance(parsed, dict):
        return {root.tag: parsed}
    return parsed


def _raise_xml_error(body: bytes) -> None:
    if body.lstrip().startswith(b"PK"):
        return
    try:
        root = etree.fromstring(
            body,
            parser=etree.XMLParser(
                resolve_entities=False,
                no_network=True,
                recover=False,
                huge_tree=False,
            ),
        )
    except etree.XMLSyntaxError as error:
        raise OpenDartError(
            "invalid_archive_response",
            "OpenDART returned neither a ZIP archive nor a valid API error",
        ) from error
    status = root.findtext(".//status") or ""
    message = root.findtext(".//message") or ""
    if status:
        raise _api_error(status, message)
    raise OpenDartError(
        "invalid_archive_response",
        "OpenDART returned XML where a ZIP archive was expected",
    )


def extract_zip_entries(
    body: bytes,
    *,
    maximum_entries: int = 2_000,
    maximum_uncompressed_bytes: int = 250_000_000,
    maximum_entry_bytes: int = 50_000_000,
) -> list[OpenDartArchiveEntry]:
    """Extract a bounded archive without path traversal or zip-bomb expansion."""

    _raise_xml_error(body)
    try:
        archive = zipfile.ZipFile(io.BytesIO(body))
    except zipfile.BadZipFile as error:
        raise OpenDartError("invalid_zip_archive", "OpenDART archive is corrupt") from error
    infos = archive.infolist()
    if len(infos) > maximum_entries:
        raise OpenDartError("archive_too_large", "OpenDART archive contains too many entries")
    total = 0
    output: list[OpenDartArchiveEntry] = []
    for info in infos:
        normalized = info.filename.replace("\\", "/")
        components = [item for item in normalized.split("/") if item not in {"", "."}]
        if (
            info.is_dir()
            or not components
            or normalized.startswith("/")
            or any(item == ".." for item in components)
            or re.match(r"^[A-Za-z]:", normalized)
        ):
            if info.is_dir():
                continue
            raise OpenDartError("unsafe_archive_path", "OpenDART archive contains an unsafe path")
        if info.flag_bits & 0x1:
            raise OpenDartError("encrypted_archive", "Encrypted OpenDART entries are unsupported")
        if info.file_size > maximum_entry_bytes:
            raise OpenDartError("archive_entry_too_large", "OpenDART archive entry is too large")
        total += info.file_size
        if total > maximum_uncompressed_bytes:
            raise OpenDartError("archive_too_large", "OpenDART archive expands beyond the limit")
        if info.compress_size and info.file_size / info.compress_size > 500:
            raise OpenDartError(
                "suspicious_compression_ratio",
                "OpenDART archive entry has an unsafe compression ratio",
            )
        with archive.open(info, "r") as source:
            data = source.read(maximum_entry_bytes + 1)
        if len(data) > maximum_entry_bytes:
            raise OpenDartError("archive_entry_too_large", "OpenDART archive entry is too large")
        output.append(OpenDartArchiveEntry("/".join(components), data))
    return output


def parse_company_directory(body: bytes) -> list[OpenDartCompany]:
    entries = extract_zip_entries(
        body,
        maximum_entries=10,
        maximum_uncompressed_bytes=100_000_000,
        maximum_entry_bytes=100_000_000,
    )
    xml_entry = next(
        (entry for entry in entries if entry.filename.casefold().endswith("corpcode.xml")),
        None,
    )
    if xml_entry is None:
        raise OpenDartError(
            "company_directory_missing",
            "OpenDART company directory archive has no CORPCODE.xml",
        )
    try:
        root = etree.fromstring(
            xml_entry.body,
            parser=etree.XMLParser(
                resolve_entities=False,
                no_network=True,
                recover=False,
                huge_tree=False,
            ),
        )
    except etree.XMLSyntaxError as error:
        raise OpenDartError(
            "invalid_company_directory",
            "OpenDART company directory XML is invalid",
        ) from error
    companies: list[OpenDartCompany] = []
    for item in root.findall(".//list"):
        corp_code = (item.findtext("corp_code") or "").strip()
        if not _CORP_CODE.fullmatch(corp_code):
            continue
        companies.append(
            OpenDartCompany(
                corp_code=corp_code,
                corp_name=(item.findtext("corp_name") or "").strip(),
                corp_eng_name=(item.findtext("corp_eng_name") or "").strip(),
                stock_code=(item.findtext("stock_code") or "").strip(),
                modify_date=(item.findtext("modify_date") or "").strip(),
            )
        )
    return companies


def match_companies(
    companies: list[OpenDartCompany],
    term: str,
    *,
    limit: int = 20,
) -> list[OpenDartCompany]:
    legal_suffixes = {
        "co",
        "company",
        "corp",
        "corporation",
        "inc",
        "incorporated",
        "limited",
        "ltd",
        "plc",
    }

    def canonical_name(value: str) -> str:
        tokens = re.findall(r"[\w]+", value.casefold(), flags=re.UNICODE)
        while tokens and tokens[-1] in legal_suffixes:
            tokens.pop()
        return "".join(tokens)

    needle = canonical_name(term)
    if not needle:
        return []

    def score(company: OpenDartCompany) -> tuple[int, str, str]:
        names = [
            canonical_name(company.corp_name),
            canonical_name(company.corp_eng_name),
            company.stock_code.casefold(),
        ]
        if needle in names:
            rank = 0
        elif any(name.startswith(needle) for name in names if name):
            rank = 1
        elif any(needle in name for name in names if name):
            rank = 2
        else:
            rank = 9
        return rank, company.corp_name, company.corp_code

    matched = [company for company in companies if score(company)[0] < 9]
    ordered = sorted(matched, key=score)
    if not ordered:
        return []
    best_rank = score(ordered[0])[0]
    return [company for company in ordered if score(company)[0] == best_rank][
        :limit
    ]


class OpenDartClient:
    """Execute OpenDART requests through the guarded, secret-redacting fetcher."""

    def __init__(self, fetcher: SafeHTTPFetcher) -> None:
        if "crtfc_key" not in fetcher.sensitive_query_parameters:
            raise ValueError(
                "OpenDartClient requires SafeHTTPFetcher sensitive_query_parameters={'crtfc_key'}"
            )
        self.fetcher = fetcher

    async def fetch(self, request: OpenDartRequest) -> tuple[FetchedPage, Any]:
        try:
            request_headers = (
                {
                    "Accept": "application/zip,application/octet-stream;q=0.9,*/*;q=0.1",
                    "Connection": "close",
                }
                if request.expected == "zip"
                else {
                    "Accept": "application/json,application/xml;q=0.9,*/*;q=0.1",
                }
            )
            page = await self.fetcher.fetch(
                request.url,
                request_headers=request_headers,
            )
        except (httpx.HTTPError, FetchFailure) as error:
            raise OpenDartError(
                "opendart_transport_error",
                f"OpenDART {request.operation} request failed ({type(error).__name__})",
            ) from error
        if request.expected == "json":
            return page, parse_json_response(page.body)
        if request.expected == "xml":
            return page, parse_xml_response(page.body)
        return page, extract_zip_entries(page.body)
