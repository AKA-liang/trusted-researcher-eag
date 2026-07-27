"""Deterministic official issuance, listing, and disclosure routes.

This module is deliberately a registry of market-specific entry points.  A
route records whether it is a directly fetchable API or an official
interactive search page, so downstream acquisition never mistakes a search
form for a completed filing lookup.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal
from urllib.parse import urlencode

from .dart import build_dart_company_search_url


_LISTING_MARKERS = re.compile(
    r"上市|发行|招股|注册|披露|公告|ipo|initial\s+public\s+offering|listing|"
    r"prospectus|filing|disclosure",
    re.IGNORECASE,
)
_SSE_HINT = re.compile(r"上交所|上海证券交易所|\bSSE\b", re.IGNORECASE)
_SZSE_HINT = re.compile(r"深交所|深圳证券交易所|\bSZSE\b", re.IGNORECASE)
_BSE_HINT = re.compile(r"北交所|北京证券交易所|\bBSE\b", re.IGNORECASE)
_HKEX_HINT = re.compile(r"港交所|香港交易所|港股|\bHKEX\b|\bSEHK\b", re.IGNORECASE)
_US_HINT = re.compile(
    r"美国证监会|纳斯达克|纽交所|\bSEC\b|\bEDGAR\b|\bNASDAQ\b|\bNYSE\b",
    re.IGNORECASE,
)
_KOREA_HINT = re.compile(
    r"韩国交易所|韩国证券交易所|韩交所|\bKRX\b|\bKOSPI\b|\bKOSDAQ\b|\bDART\b",
    re.IGNORECASE,
)
_KOREA_ENTITY = re.compile(r"海力士|SK\s*hynix|하이닉스", re.IGNORECASE)

# Keep compatibility with historical fixtures that contain mojibake, while
# restoring the real multilingual terms used by current user questions.
_LISTING_MARKERS = re.compile(
    _LISTING_MARKERS.pattern
    + r"|上市|发行|招股|注册|披露|公告|年报|财报|财务报告|annual\s+report",
    re.IGNORECASE,
)
_SSE_HINT = re.compile(
    _SSE_HINT.pattern + r"|上交所|上海证券交易所",
    re.IGNORECASE,
)
_SZSE_HINT = re.compile(
    _SZSE_HINT.pattern + r"|深交所|深圳证券交易所",
    re.IGNORECASE,
)
_BSE_HINT = re.compile(
    _BSE_HINT.pattern + r"|北交所|北京证券交易所",
    re.IGNORECASE,
)
_HKEX_HINT = re.compile(
    _HKEX_HINT.pattern + r"|港交所|香港交易所|港股",
    re.IGNORECASE,
)
_US_HINT = re.compile(
    _US_HINT.pattern + r"|美国证监会|纳斯达克|纽交所",
    re.IGNORECASE,
)
_KOREA_HINT = re.compile(
    _KOREA_HINT.pattern + r"|韩国交易所|韩国证券交易所|韩交所|韩国金融监督院",
    re.IGNORECASE,
)
_KOREA_ENTITY = re.compile(
    _KOREA_ENTITY.pattern + r"|海力士|SK\s*hynix|하이닉스|에스케이하이닉스",
    re.IGNORECASE,
)

_AUDIT_ID = re.compile(
    r"(?:stockAuditNum|auditId)[^0-9]{0,40}([0-9]{3,10})", re.IGNORECASE
)
_SECURITY_CODE = re.compile(
    r"(?:证券代码|security[_ ]?code|companyCode|s_companyCode)[^0-9]{0,40}"
    r"([034689][0-9]{5})",
    re.IGNORECASE,
)
_CIK = re.compile(
    r"(?:\bCIK\b|central\s+index\s+key)[^0-9]{0,20}([0-9]{1,10})", re.IGNORECASE
)
_HK_STOCK_CODE = re.compile(
    r"(?:港股代码|HKEX\s*(?:code)?|stock\s*code)[^0-9]{0,20}([0-9]{4,5})",
    re.IGNORECASE,
)
_KRX_STOCK_CODE = re.compile(
    r"(?:KRX|KOSPI|KOSDAQ|韩国股票代码)[^0-9]{0,20}([0-9]{6})", re.IGNORECASE
)
_KRX_LOOKUP_SHORT_CODE = re.compile(
    r"repisusrtcd2[^0-9]{0,40}([0-9]{6})", re.IGNORECASE
)
_KRX_LOOKUP_ISSUER_CODE = re.compile(r"isurcd[^0-9]{0,40}([0-9]{5})", re.IGNORECASE)
_KRX_LOOKUP_SECURITY_ID = re.compile(
    r"repisucd[^A-Z0-9]{0,40}(KR[A-Z0-9]{10})", re.IGNORECASE
)
_KRX_LOOKUP_NAME = re.compile(
    r"comabbrv[^\"'\r\n]{0,20}[\"']([^\"'\r\n]{2,80})[\"']", re.IGNORECASE
)

AccessMode = Literal["json_api", "xml_feed", "official_search", "browser_form"]


@dataclass(frozen=True, slots=True)
class OfficialFilingRoute:
    url: str
    kind: str
    label: str
    identifier: str
    priority: float
    exchange: str = "sse"
    access_mode: AccessMode = "official_search"
    capability: str = "filing_search"


def _with_query(base: str, params: dict[str, str]) -> str:
    return f"{base}?{urlencode(params)}"


def _sse_url(endpoint: str, params: dict[str, str]) -> str:
    return _with_query(f"https://query.sse.com.cn/{endpoint}", params)


def _entity_terms(values: list[str]) -> list[str]:
    terms: list[str] = []
    for value in values:
        normalized = " ".join(value.split()).strip(" ，。;；()（）")
        if len(normalized) < 2 or normalized.casefold() in {
            "ipo",
            "上市",
            "发行",
            "listing",
        }:
            continue
        normalized = re.sub(r"[（(].*?[）)]", "", normalized).strip()
        if len(normalized) > 60:
            continue
        terms.append(normalized)
    return list(dict.fromkeys(terms))[:8]


def _append_sse_routes(
    routes: list[OfficialFilingRoute],
    *,
    terms: list[str],
    audit_ids: list[str],
    security_codes: list[str],
    as_of: date,
) -> None:
    for term in terms:
        routes.append(
            OfficialFilingRoute(
                url=_sse_url(
                    "commonSoaQuery.do",
                    {
                        "sqlId": "SH_XM_LB",
                        "keyword": term,
                        "issueMarketType": "1,2",
                        "currStatus": "",
                        "province": "",
                        "csrcCode": "",
                        "auditApplyDateBegin": "",
                        "auditApplyDateEnd": "",
                        "order": "updateDate|desc,stockAuditNum|desc",
                        "isPagination": "true",
                        "pageHelp.pageSize": "25",
                        "pageHelp.pageNo": "1",
                        "pageHelp.beginPage": "1",
                        "pageHelp.cacheSize": "1",
                        "pageHelp.endPage": "1",
                    },
                ),
                kind="sse_ipo_project_search",
                label=f"SSE official IPO project/status search: {term}",
                identifier=term,
                priority=99.0,
                exchange="sse",
                access_mode="json_api",
                capability="project_status",
            )
        )
        routes.append(
            OfficialFilingRoute(
                url=_with_query(
                    "https://www.sse.com.cn/home/search/index.shtml",
                    {"webswd": f"{term} 发行 上市 招股说明书"},
                ),
                kind="sse_official_site_search",
                label=f"SSE official latest issuance/listing search: {term}",
                identifier=term,
                priority=91.0,
                exchange="sse",
                access_mode="official_search",
                capability="latest_disclosures",
            )
        )

    for audit_id in audit_ids[:12]:
        routes.append(
            OfficialFilingRoute(
                url=_sse_url(
                    "commonSoaQuery.do",
                    {
                        "sqlId": "GP_COMMON_FILE_SEARCH",
                        "auditId": audit_id,
                        "marketType": "1,2",
                        "isPagination": "false",
                    },
                ),
                kind="sse_ipo_project_files",
                label=f"SSE official IPO project files: {audit_id}",
                identifier=audit_id,
                priority=100.0,
                exchange="sse",
                access_mode="json_api",
                capability="project_files",
            )
        )

    begin = (as_of - timedelta(days=1095)).isoformat()
    for security_code in security_codes[:12]:
        routes.append(
            OfficialFilingRoute(
                url=_sse_url(
                    "security/stock/queryCompanyStatementNew.do",
                    {
                        "isPagination": "true",
                        "productId": security_code,
                        "keyWord": "",
                        "isNew": "1",
                        "reportType2": "",
                        "reportType": "ALL",
                        "beginDate": begin,
                        "endDate": as_of.isoformat(),
                        "pageHelp.pageSize": "100",
                        "pageHelp.pageCount": "50",
                        "pageHelp.pageNo": "1",
                        "pageHelp.beginPage": "1",
                        "pageHelp.cacheSize": "1",
                        "pageHelp.endPage": "5",
                    },
                ),
                kind="sse_company_announcements",
                label=f"SSE official company announcements: {security_code}",
                identifier=security_code,
                priority=100.0,
                exchange="sse",
                access_mode="json_api",
                capability="company_announcements",
            )
        )


def _append_mainland_peer_routes(
    routes: list[OfficialFilingRoute],
    *,
    terms: list[str],
    szse_security_codes: list[str],
    bse_security_codes: list[str],
    include_szse: bool,
    include_bse: bool,
) -> None:
    for term in terms:
        if include_szse:
            routes.extend(
                [
                    OfficialFilingRoute(
                        url=_with_query(
                            "https://www.szse.cn/listing/projectdynamic/ipo/index.html",
                            {"keywords": term},
                        ),
                        kind="szse_ipo_project_search",
                        label=f"SZSE official issuance/listing project search: {term}",
                        identifier=term,
                        priority=97.0,
                        exchange="szse",
                        access_mode="browser_form",
                        capability="project_status_and_files",
                    ),
                    OfficialFilingRoute(
                        url=_with_query(
                            "https://www.szse.cn/application/search/index.html",
                            {"keyword": f"{term} 发行 上市 招股说明书"},
                        ),
                        kind="szse_official_site_search",
                        label=f"SZSE official latest disclosure search: {term}",
                        identifier=term,
                        priority=90.0,
                        exchange="szse",
                        access_mode="official_search",
                        capability="latest_disclosures",
                    ),
                ]
            )
        if include_bse:
            routes.extend(
                [
                    OfficialFilingRoute(
                        url=_with_query(
                            "https://www.bse.cn/audit/project_news.html",
                            {"companyName": term},
                        ),
                        kind="bse_ipo_project_search",
                        label=f"BSE official issuance/listing project search: {term}",
                        identifier=term,
                        priority=96.0,
                        exchange="bse",
                        access_mode="browser_form",
                        capability="project_status",
                    ),
                    OfficialFilingRoute(
                        url=_with_query(
                            "https://www.bse.cn/audit/audit_disclosure.html",
                            {"companyName": term},
                        ),
                        kind="bse_ipo_project_files",
                        label=f"BSE official audit disclosure search: {term}",
                        identifier=term,
                        priority=96.0,
                        exchange="bse",
                        access_mode="browser_form",
                        capability="project_files",
                    ),
                ]
            )

    if include_szse:
        for security_code in szse_security_codes[:12]:
            routes.append(
                OfficialFilingRoute(
                    url=_with_query(
                        "https://www.szse.cn/disclosure/listed/notice/index.html",
                        {"stock": security_code},
                    ),
                    kind="szse_company_announcements",
                    label=f"SZSE official company announcements: {security_code}",
                    identifier=security_code,
                    priority=100.0,
                    exchange="szse",
                    access_mode="browser_form",
                    capability="company_announcements",
                )
            )

    if include_bse:
        for security_code in bse_security_codes[:12]:
            routes.append(
                OfficialFilingRoute(
                    url=_with_query(
                        "https://www.bse.cn/disclosure/announcement.html",
                        {"companyCode": security_code},
                    ),
                    kind="bse_company_announcements",
                    label=f"BSE official company announcements: {security_code}",
                    identifier=security_code,
                    priority=100.0,
                    exchange="bse",
                    access_mode="browser_form",
                    capability="company_announcements",
                )
            )


def _partition_mainland_security_codes(
    codes: list[str],
    *,
    explicit_sse: bool,
    explicit_szse: bool,
    explicit_bse: bool,
) -> tuple[list[str], list[str], list[str]]:
    """Route a six-digit security code only to plausible mainland markets."""

    sse: list[str] = []
    szse: list[str] = []
    bse: list[str] = []
    explicit = explicit_sse or explicit_szse or explicit_bse
    for code in codes:
        if explicit:
            if explicit_sse:
                sse.append(code)
            if explicit_szse:
                szse.append(code)
            if explicit_bse:
                bse.append(code)
            continue
        if code.startswith(("60", "68", "90")):
            sse.append(code)
        elif code.startswith(("00", "20", "30")):
            szse.append(code)
        elif code.startswith(("4", "8", "92")):
            bse.append(code)
    return sse, szse, bse


def _append_hkex_routes(
    routes: list[OfficialFilingRoute], *, terms: list[str], stock_codes: list[str]
) -> None:
    for identifier in [*stock_codes, *terms]:
        routes.append(
            OfficialFilingRoute(
                url=_with_query(
                    "https://www1.hkexnews.hk/search/titlesearch.xhtml",
                    {"lang": "en", "query": identifier},
                ),
                kind="hkex_title_search",
                label=f"HKEXnews official title/document search: {identifier}",
                identifier=identifier,
                priority=98.0,
                exchange="hkex",
                access_mode="browser_form",
                capability="announcements_and_listing_documents",
            )
        )


def _append_sec_routes(
    routes: list[OfficialFilingRoute], *, terms: list[str], ciks: list[str]
) -> None:
    for cik in ciks:
        padded = cik.zfill(10)
        routes.append(
            OfficialFilingRoute(
                url=f"https://data.sec.gov/submissions/CIK{padded}.json",
                kind="sec_company_submissions",
                label=f"SEC EDGAR company submissions JSON: CIK {padded}",
                identifier=padded,
                priority=100.0,
                exchange="sec",
                access_mode="json_api",
                capability="company_filings_and_history",
            )
        )
    for term in terms:
        routes.extend(
            [
                OfficialFilingRoute(
                    url=f"https://www.sec.gov/edgar/search/#/q={urlencode({'q': term})[2:]}",
                    kind="sec_edgar_full_text_search",
                    label=f"SEC EDGAR official full-text filing search: {term}",
                    identifier=term,
                    priority=96.0,
                    exchange="sec",
                    access_mode="browser_form",
                    capability="filing_search",
                ),
                OfficialFilingRoute(
                    url=_with_query(
                        "https://www.sec.gov/cgi-bin/browse-edgar",
                        {
                            "action": "getcompany",
                            "company": term,
                            "owner": "exclude",
                            "count": "40",
                            "output": "atom",
                        },
                    ),
                    kind="sec_company_filings_atom",
                    label=f"SEC EDGAR official company filing feed: {term}",
                    identifier=term,
                    priority=94.0,
                    exchange="sec",
                    access_mode="xml_feed",
                    capability="company_filings",
                ),
            ]
        )


def _append_korea_routes(
    routes: list[OfficialFilingRoute],
    *,
    terms: list[str],
    stock_codes: list[str],
    resolved_short_codes: list[str],
    issuer_codes: list[str],
    security_ids: list[str],
    resolved_names: list[str],
    as_of: date,
) -> None:
    for stock_code in stock_codes:
        routes.append(
            OfficialFilingRoute(
                url=_with_query(
                    "https://kind.krx.co.kr/common/searchcorpname.do",
                    {
                        "method": "searchCorpNameJson",
                        "searchCodeType": "number",
                        "searchCorpName": stock_code,
                    },
                ),
                kind="krx_issuer_lookup",
                label=f"KRX KIND official issuer-code lookup: {stock_code}",
                identifier=stock_code,
                priority=100.0,
                exchange="krx",
                access_mode="json_api",
                capability="issuer_identifier_resolution",
            )
        )

    # The lookup API returns all identifiers required by KIND's disclosure
    # result endpoint.  They are intentionally followed in a later research
    # round instead of guessing issuer identifiers from a six-digit ticker.
    resolved_count = min(
        len(resolved_short_codes),
        len(issuer_codes),
        len(security_ids),
        len(resolved_names),
    )
    for index in range(resolved_count):
        short_code = resolved_short_codes[index]
        routes.append(
            OfficialFilingRoute(
                url=_with_query(
                    "https://kind.krx.co.kr/disclosureSimpleSearch.do",
                    {
                        "method": "mainDisclosureSearchResult",
                        "pageType": "main",
                        "searchCorpName": resolved_names[index],
                        "repIsuSrtCd": f"A{short_code}",
                        "isurCd": issuer_codes[index],
                        "repIsuCd": security_ids[index],
                        "listStatCd": "Y",
                        "secugrpId": "ST",
                        "formUpClassCd": "00",
                        "currentPageSize": "100",
                        "pageIndex": "1",
                    },
                ),
                kind="krx_kind_disclosure_results",
                label=f"KRX KIND official disclosure results: {resolved_names[index]}",
                identifier=short_code,
                priority=100.0,
                exchange="krx",
                access_mode="official_search",
                capability="exchange_disclosures",
            )
        )

    identifiers = list(dict.fromkeys([*stock_codes, *terms]))
    for identifier in identifiers:
        routes.append(
            OfficialFilingRoute(
                url=_with_query(
                    "https://kind.krx.co.kr/disclosureSimpleSearch.do",
                    {
                        "method": "disclosureSimpleSearchMain",
                        "searchCorpName": identifier,
                    },
                ),
                kind="krx_kind_disclosure_search",
                label=f"KRX KIND official disclosure search: {identifier}",
                identifier=identifier,
                priority=98.0,
                exchange="krx",
                access_mode="browser_form",
                capability="exchange_disclosures",
            )
        )
    for identifier in terms:
        routes.append(
            OfficialFilingRoute(
                url=build_dart_company_search_url(
                    identifier,
                    start_date=(as_of - timedelta(days=1095)).strftime("%Y%m%d"),
                    end_date=as_of.strftime("%Y%m%d"),
                ),
                kind="dart_company_disclosure_search",
                label=f"Korea DART official company disclosure search: {identifier}",
                identifier=identifier,
                priority=99.0,
                exchange="dart",
                access_mode="official_search",
                capability="regulatory_filings",
            )
        )


def derive_official_filing_routes(
    *,
    question: str,
    subject_entities: list[str],
    as_of: date,
    observed_texts: list[str] | tuple[str, ...] = (),
) -> list[OfficialFilingRoute]:
    """Return relevant official-market routes justified by the task or observed IDs."""

    corpus = "\n".join([question, *subject_entities, *observed_texts])
    active = bool(_LISTING_MARKERS.search(question))
    audit_ids = list(dict.fromkeys(_AUDIT_ID.findall(corpus)))
    security_codes = list(dict.fromkeys(_SECURITY_CODE.findall(corpus)))
    ciks = list(dict.fromkeys(_CIK.findall(corpus)))
    hk_codes = list(dict.fromkeys(_HK_STOCK_CODE.findall(corpus)))
    krx_codes = list(dict.fromkeys(_KRX_STOCK_CODE.findall(corpus)))
    resolved_short_codes = list(dict.fromkeys(_KRX_LOOKUP_SHORT_CODE.findall(corpus)))
    issuer_codes = list(dict.fromkeys(_KRX_LOOKUP_ISSUER_CODE.findall(corpus)))
    security_ids = list(dict.fromkeys(_KRX_LOOKUP_SECURITY_ID.findall(corpus)))
    resolved_names = list(dict.fromkeys(_KRX_LOOKUP_NAME.findall(corpus)))
    explicit_market_hint = any(
        pattern.search(corpus)
        for pattern in (
            _SSE_HINT,
            _SZSE_HINT,
            _BSE_HINT,
            _HKEX_HINT,
            _US_HINT,
            _KOREA_HINT,
        )
    )
    if not active and not explicit_market_hint and not any(
        [
            audit_ids,
            security_codes,
            ciks,
            hk_codes,
            krx_codes,
            resolved_short_codes,
            issuer_codes,
            security_ids,
        ]
    ):
        return []

    terms = _entity_terms(subject_entities)
    mainland_terms = [term for term in terms if not _KOREA_ENTITY.search(term)] or terms
    korea_terms = [term for term in terms if _KOREA_ENTITY.search(term)]
    explicit_sse = bool(_SSE_HINT.search(corpus))
    explicit_szse = bool(_SZSE_HINT.search(corpus))
    explicit_bse = bool(_BSE_HINT.search(corpus))
    explicit_mainland_market = explicit_sse or explicit_szse or explicit_bse
    sse_security_codes, szse_security_codes, bse_security_codes = (
        _partition_mainland_security_codes(
            security_codes,
            explicit_sse=explicit_sse,
            explicit_szse=explicit_szse,
            explicit_bse=explicit_bse,
        )
    )
    explicit_foreign_market = bool(
        _HKEX_HINT.search(corpus)
        or _US_HINT.search(corpus)
        or _KOREA_HINT.search(corpus)
    )
    has_mainland_subject = any(
        re.search(r"[\u4e00-\u9fff]", term) and not _KOREA_ENTITY.search(term)
        for term in terms
    )
    generic_mainland_search = bool(
        active
        and not explicit_mainland_market
        and (not explicit_foreign_market or has_mainland_subject)
    )
    mainland_relevant = bool(
        audit_ids
        or sse_security_codes
        or szse_security_codes
        or bse_security_codes
        or explicit_mainland_market
        or generic_mainland_search
    )

    routes: list[OfficialFilingRoute] = []
    if mainland_relevant:
        include_sse = bool(
            audit_ids or sse_security_codes or explicit_sse or generic_mainland_search
        )
        include_szse = bool(
            szse_security_codes or explicit_szse or generic_mainland_search
        )
        include_bse = bool(
            bse_security_codes or explicit_bse or generic_mainland_search
        )
        if include_sse:
            _append_sse_routes(
                routes,
                terms=mainland_terms
                if (explicit_sse or generic_mainland_search)
                else [],
                audit_ids=audit_ids,
                security_codes=sse_security_codes,
                as_of=as_of,
            )
        _append_mainland_peer_routes(
            routes,
            terms=mainland_terms,
            szse_security_codes=szse_security_codes,
            bse_security_codes=bse_security_codes,
            include_szse=include_szse,
            include_bse=include_bse,
        )
    if _HKEX_HINT.search(corpus) or hk_codes:
        _append_hkex_routes(routes, terms=terms, stock_codes=hk_codes)
    if _US_HINT.search(corpus) or ciks:
        _append_sec_routes(routes, terms=terms, ciks=ciks)
    if _KOREA_HINT.search(corpus) or _KOREA_ENTITY.search(corpus) or krx_codes:
        _append_korea_routes(
            routes,
            terms=korea_terms or terms,
            stock_codes=krx_codes,
            resolved_short_codes=resolved_short_codes,
            issuer_codes=issuer_codes,
            security_ids=security_ids,
            resolved_names=resolved_names,
            as_of=as_of,
        )

    unique: dict[str, OfficialFilingRoute] = {}
    for route in routes:
        unique.setdefault(route.url, route)
    return list(unique.values())
