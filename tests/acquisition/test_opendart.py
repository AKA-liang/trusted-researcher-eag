from __future__ import annotations

import io
import json
import zipfile
from datetime import date
from urllib.parse import parse_qs, urlsplit

import pytest
import httpx

from trusted_researcher.acquisition.http_fetcher import SafeHTTPFetcher
from trusted_researcher.acquisition.opendart import (
    OpenDartClient,
    OpenDartError,
    build_corp_code_request,
    build_disclosure_list_request,
    build_financial_statement_request,
    build_original_document_request,
    build_xbrl_request,
    extract_zip_entries,
    match_companies,
    parse_company_directory,
    parse_json_response,
    parse_xml_response,
)


KEY = "a" * 40


def _zip(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in files.items():
            archive.writestr(name, body)
    return buffer.getvalue()


def test_request_builders_cover_list_original_zip_xbrl_and_financial_json() -> None:
    requests = [
        build_corp_code_request(KEY),
        build_disclosure_list_request(
            KEY,
            corp_code="00164779",
            start_date=date(2025, 1, 1),
            end_date=date(2025, 12, 31),
            page=2,
        ),
        build_original_document_request(KEY, rcept_no="20250319000665"),
        build_xbrl_request(
            KEY,
            rcept_no="20250319000665",
            report_code="11011",
        ),
        build_financial_statement_request(
            KEY,
            corp_code="00164779",
            business_year=2025,
            report_code="11011",
        ),
    ]
    assert [request.operation for request in requests] == [
        "company_directory",
        "disclosure_list",
        "original_document",
        "xbrl_original",
        "full_financial_statements",
    ]
    for request in requests:
        query = parse_qs(urlsplit(request.url).query)
        assert query["crtfc_key"] == [KEY]
    assert parse_qs(urlsplit(requests[1].url).query)["page_no"] == ["2"]
    assert requests[2].expected == "zip"
    assert requests[4].expected == "json"


@pytest.mark.parametrize(
    "builder",
    [
        lambda: build_corp_code_request("short"),
        lambda: build_original_document_request(KEY, rcept_no="123"),
        lambda: build_xbrl_request(
            KEY, rcept_no="20250319000665", report_code="invalid"
        ),
        lambda: build_financial_statement_request(
            KEY,
            corp_code="00164779",
            business_year=2025,
            report_code="11011",
            fs_division="invalid",
        ),
    ],
)
def test_request_builders_reject_invalid_identifiers(builder) -> None:
    with pytest.raises((ValueError, OpenDartError)):
        builder()


def test_json_status_has_deterministic_error_code() -> None:
    with pytest.raises(OpenDartError) as caught:
        parse_json_response(
            json.dumps({"status": "020", "message": "limit"}).encode()
        )
    assert caught.value.code == "rate_limit_exceeded"
    assert caught.value.upstream_status == "020"


def test_xml_variants_and_repeated_list_rows_are_supported() -> None:
    list_request = build_disclosure_list_request(
        KEY,
        corp_code="00164779",
        start_date=date(2025, 1, 1),
        end_date=date(2025, 12, 31),
        response_format="xml",
    )
    financial_request = build_financial_statement_request(
        KEY,
        corp_code="00164779",
        business_year=2025,
        report_code="11011",
        response_format="xml",
    )
    assert urlsplit(list_request.url).path.endswith("/list.xml")
    assert list_request.expected == "xml"
    assert urlsplit(financial_request.url).path.endswith(
        "/fnlttSinglAcntAll.xml"
    )
    payload = parse_xml_response(
        b"""<result><status>000</status><message>OK</message>
        <list><rcept_no>20250319000665</rcept_no></list>
        <list><rcept_no>20250319000666</rcept_no></list></result>"""
    )
    assert [item["rcept_no"] for item in payload["list"]] == [
        "20250319000665",
        "20250319000666",
    ]


def test_company_directory_zip_is_bounded_and_searchable() -> None:
    body = _zip(
        {
            "CORPCODE.xml": b"""<?xml version="1.0" encoding="UTF-8"?>
            <result>
              <list><corp_code>00164779</corp_code><corp_name>SK hynix</corp_name>
              <corp_eng_name>SK hynix Inc.</corp_eng_name><stock_code>000660</stock_code>
              <modify_date>20250701</modify_date></list>
              <list><corp_code>00126380</corp_code><corp_name>Samsung Electronics</corp_name>
              <corp_eng_name>Samsung Electronics Co., Ltd.</corp_eng_name>
              <stock_code>005930</stock_code><modify_date>20250701</modify_date></list>
            </result>"""
        }
    )
    companies = parse_company_directory(body)
    assert len(companies) == 2
    assert match_companies(companies, "000660")[0].corp_code == "00164779"
    assert match_companies(companies, "SK hynix")[0].stock_code == "000660"


def test_exact_company_match_does_not_expand_to_similarly_named_subsidiaries() -> None:
    from trusted_researcher.acquisition.opendart import OpenDartCompany

    companies = [
        OpenDartCompany(
            "00164779",
            "SK\ud558\uc774\ub2c9\uc2a4",
            "SK hynix Inc.",
            "000660",
            "20250701",
        ),
        OpenDartCompany(
            "01265516",
            "\uc5d0\uc2a4\ucf00\uc774\ud558\uc774\ub2c9\uc2a4\uc2dc\uc2a4\ud15c\uc544\uc774\uc528",
            "SK hynix system IC Inc.",
            "",
            "20250701",
        ),
    ]
    assert [item.corp_code for item in match_companies(companies, "SK hynix")] == [
        "00164779"
    ]


def test_archive_rejects_path_traversal_and_xml_api_error() -> None:
    with pytest.raises(OpenDartError, match="unsafe path"):
        extract_zip_entries(_zip({"../outside.xml": b"bad"}))
    with pytest.raises(OpenDartError) as caught:
        extract_zip_entries(
            b"<result><status>014</status><message>missing</message></result>"
        )
    assert caught.value.code == "file_not_found"


@pytest.mark.asyncio
async def test_zip_client_forces_fresh_connection_and_redacts_key() -> None:
    archive_body = _zip({"CORPCODE.xml": b"<result/>"})
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/robots.txt":
            return httpx.Response(404, request=request)
        return httpx.Response(
            200,
            content=archive_body,
            headers={"content-type": "application/zip"},
            request=request,
        )

    async def resolver(_host, _port, _policy):
        return ("203.0.113.10",)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        fetcher = SafeHTTPFetcher(
            client,
            allowed_domains={"opendart.fss.or.kr"},
            resolver=resolver,
            sensitive_query_parameters={"crtfc_key"},
        )
        page, entries = await OpenDartClient(fetcher).fetch(
            build_corp_code_request(KEY)
        )

    assert seen[-1].headers["connection"] == "close"
    assert seen[-1].headers["accept"].startswith("application/zip")
    assert entries[0].filename == "CORPCODE.xml"
    assert KEY not in repr((page, fetcher.request_trace))
