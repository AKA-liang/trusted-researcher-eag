from __future__ import annotations

from datetime import date
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from trusted_researcher.acquisition.mainland_exchange_connectors import (
    BSE_ORIGIN,
    SZSE_DISCLOSURE_ORIGIN,
    SZSE_REPORT_ORIGIN,
    MainlandExchangeConnectorError,
    build_bse_announcement_request,
    build_bse_audit_disclosure_request,
    build_bse_project_detail_request,
    build_bse_project_search_request,
    build_szse_announcement_request,
    build_szse_project_detail_request,
    build_szse_project_search_request,
    parse_bse_disclosures,
    parse_bse_project_detail,
    parse_bse_project_search,
    parse_szse_announcements,
    parse_szse_project_detail,
    parse_szse_project_search,
)


def _jsonp(payload: object) -> bytes:
    return f"callback({json.dumps(payload, ensure_ascii=False)});".encode()


def test_szse_project_requests_are_replayable_gets() -> None:
    request = build_szse_project_search_request(
        "华润",
        page_index=2,
        page_size=25,
        board_code="12",
        start_date=date(2025, 1, 1),
        end_date=date(2026, 7, 23),
    )
    query = parse_qs(urlsplit(request.url).query, keep_blank_values=True)

    assert request.method == "GET"
    assert request.bootstrap_url is None
    assert query["keywords"] == ["华润"]
    assert query["bizType"] == ["1"]
    assert query["pageIndex"] == ["2"]
    assert query["pageSize"] == ["25"]
    assert query["boardCode"] == ["12"]
    assert query["startDate"] == ["2025-01-01"]
    assert query["endDate"] == ["2026-07-23"]

    detail = build_szse_project_detail_request(1003549)
    assert detail.method == "GET"
    assert parse_qs(urlsplit(detail.url).query) == {"id": ["1003549"]}


def test_szse_project_search_and_detail_preserve_pagination_and_documents() -> None:
    page = parse_szse_project_search(
        json.dumps(
            {
                "pageIndex": 0,
                "pageSize": 10,
                "totalSize": 11,
                "totalPage": 2,
                "data": [
                    {
                        "prjid": 1003549,
                        "cmpnm": "华润新能源控股有限公司",
                        "prjst": "注册生效",
                    }
                ],
            },
            ensure_ascii=False,
        ).encode()
    )
    assert page.total_elements == 11
    assert page.total_pages == 2
    assert page.has_next is True
    assert page.rows[0]["prjid"] == 1003549

    detail = parse_szse_project_detail(
        json.dumps(
            {
                "data": {
                    "prjid": 1003549,
                    "cmpnm": "华润新能源控股有限公司",
                    "cmpcode": "",
                    "prjst": "注册生效",
                    "updtdt": "2026-05-18",
                    "disclosureMaterials": [
                        {
                            "dfid": 72968,
                            "cmpnm": "华润新能源控股有限公司",
                            "dfnm": "1-1 招股说明书.pdf",
                            "dfext": "pdf",
                            "dfpth": "/UpFiles/rasinfodisc1/202605/report.pdf",
                            "ddtime": "2026-05-05 11:09:31",
                        }
                    ],
                    "registrationResultAttachment": [
                        {
                            "dfid": 73159,
                            "dftitle": "同意首次公开发行股票注册的批复",
                            "dfext": "pdf",
                            "dfpth": "/UpFiles/rasinfodisc1/202605/approval.pdf",
                            "ddt": "2026-05-18",
                        }
                    ],
                }
            },
            ensure_ascii=False,
        ).encode()
    )
    assert detail.project_id == 1003549
    assert detail.status == "注册生效"
    assert [item.source_section for item in detail.documents] == [
        "registrationResultAttachment",
        "disclosureMaterials",
    ]
    assert all(
        item.document_url.startswith(f"{SZSE_REPORT_ORIGIN}/")
        for item in detail.documents
    )


def test_szse_announcement_post_and_pdf_pagination() -> None:
    request = build_szse_announcement_request("000001", page_number=2, page_size=50)
    assert request.method == "POST"
    assert request.form == ()
    assert request.json_body == {
        "pageSize": 50,
        "pageNum": 2,
        "stock": ["000001"],
        "channelCode": ["listedNotice_disc"],
    }
    assert dict(request.headers)["Content-Type"] == "application/json"

    page = parse_szse_announcements(
        json.dumps(
            {
                "announceCount": 101,
                "data": [
                    {
                        "id": "row-id",
                        "annId": 1225406051,
                        "title": "平安银行：董事会决议公告",
                        "publishTime": "2026-07-03 00:00:00",
                        "attachPath": "/disc/disk03/finalpage/2026-07-03/notice.PDF",
                        "attachFormat": "PDF",
                        "secCode": ["000001"],
                        "secName": ["平安银行"],
                    }
                ],
            },
            ensure_ascii=False,
        ).encode(),
        page_number=2,
        page_size=50,
    )
    assert page.page_index == 1
    assert page.total_pages == 3
    assert page.has_next is True
    assert page.documents[0].title == "平安银行：董事会决议公告"
    assert page.documents[0].company_name == "平安银行"
    assert page.documents[0].document_url == (
        f"{SZSE_DISCLOSURE_ORIGIN}/download/disc/disk03/finalpage/"
        "2026-07-03/notice.PDF"
    )


def test_bse_project_requests_require_cookie_bootstrap_but_not_login() -> None:
    request = build_bse_project_search_request("环能涡轮", page_index=3)
    form = dict(request.form)
    assert request.method == "POST"
    assert request.bootstrap_url == f"{BSE_ORIGIN}/audit/project_news.html"
    assert request.url.endswith("/projectNewsController/infoResult.do?callback=callback")
    assert form["keyword"] == "环能涡轮"
    assert form["page"] == "3"
    assert ("needFields[]", "id") in request.form
    assert ("needFields[]", "updateDate") in request.form

    detail = build_bse_project_detail_request(732)
    assert detail.form == (("id", "732"),)
    assert "project_news_detail.html?id=732" in (detail.bootstrap_url or "")


def test_bse_project_jsonp_and_detail_recursively_find_all_pdf_sections() -> None:
    page = parse_bse_project_search(
        _jsonp(
            [
                {
                    "countsInfo": [{"cnt": 2, "status": "P02"}],
                    "listInfo": {
                        "content": [
                            {
                                "id": 732,
                                "stockCode": "874798",
                                "stockName": "环能涡轮",
                                "companyName": "常州环能涡轮动力股份有限公司",
                                "status": "P03",
                            }
                        ],
                        "number": 0,
                        "size": 20,
                        "totalElements": 21,
                        "totalPages": 2,
                    },
                }
            ]
        )
    )
    assert page.total_elements == 21
    assert page.has_next is True
    assert page.rows[0]["id"] == 732

    detail = parse_bse_project_detail(
        _jsonp(
            [
                {
                    "projectNews": {
                        "id": 732,
                        "stockCode": "874798",
                        "companyName": "常州环能涡轮动力股份有限公司",
                        "status": "P03",
                    },
                    "xxgkInfo": {
                        "GPFXSMS": {
                            "SBG": [
                                {
                                    "companyCd": "874798",
                                    "companyName": "环能涡轮",
                                    "disclosureCode": "prospectus",
                                    "disclosureTitle": "招股说明书（申报稿）",
                                    "publishDate": "2025-12-30",
                                    "fileExt": "pdf",
                                    "destFilePath": "/disclosure/2025/prospectus.pdf",
                                }
                            ]
                        }
                    },
                    "wxhfhInfo": [
                        {
                            "companyCd": "874798",
                            "companyName": "环能涡轮",
                            "disclosureCode": "inquiry",
                            "disclosureTitle": "第二轮审核问询回复",
                            "publishDate": "2026-07-10",
                            "fileExt": "pdf",
                            "destFilePath": "/disclosure/2026/inquiry.pdf",
                        }
                    ],
                }
            ]
        )
    )
    assert detail.project_id == 732
    assert len(detail.documents) == 2
    assert detail.documents[0].title == "第二轮审核问询回复"
    assert {item.document_url for item in detail.documents} == {
        f"{BSE_ORIGIN}/disclosure/2025/prospectus.pdf",
        f"{BSE_ORIGIN}/disclosure/2026/inquiry.pdf",
    }


def test_bse_audit_and_company_disclosure_specs_and_parser() -> None:
    audit = build_bse_audit_disclosure_request(
        "环能涡轮",
        start_date=date(2025, 7, 23),
        end_date=date(2026, 7, 23),
        page_index=1,
    )
    audit_form = dict(audit.form)
    assert audit.bootstrap_url == f"{BSE_ORIGIN}/audit/audit_disclosure.html"
    assert audit_form["disclosureType"] == "9530"
    assert audit_form["startTime"] == "2025-07-23"
    assert audit_form["endTime"] == "2026-07-23"
    assert audit_form["page"] == "1"

    company = build_bse_announcement_request("920118", page_index=2, keyword="年度报告")
    company_form = dict(company.form)
    assert company_form["companyCd"] == "920118"
    assert company_form["keyword"] == "年度报告"
    assert company_form["page"] == "2"
    assert company.bootstrap_url and "companyCode=920118" in company.bootstrap_url

    result = parse_bse_disclosures(
        _jsonp(
            [
                {
                    "listInfo": {
                        "content": [
                            {
                                "companyCd": "920118",
                                "companyName": "太湖远大",
                                "disclosureCode": "annual",
                                "disclosureTitle": "[定期报告]太湖远大:2025年年度报告",
                                "publishDate": "2026-04-23",
                                "fileExt": "pdf",
                                "destFilePath": "/disclosure/2026/annual.pdf",
                            }
                        ],
                        "number": 2,
                        "size": 20,
                        "totalElements": 61,
                        "totalPages": 4,
                    }
                }
            ]
        ),
        source_section="company_announcements",
    )
    assert result.has_next is True
    assert result.documents[0].document_url == (
        f"{BSE_ORIGIN}/disclosure/2026/annual.pdf"
    )


def test_malformed_jsonp_fails_explicitly() -> None:
    with pytest.raises(MainlandExchangeConnectorError):
        parse_bse_project_search(b"callback(not-json)")
