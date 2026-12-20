"""Deterministic, keyless navigation helpers for Korea's public DART website.

The OpenDART JSON/XML APIs require an authentication key.  The public DART
website does not, but much of its navigation is encoded in JavaScript calls and
``<option>`` values rather than ordinary links.  This module converts those
actions into replayable GET URLs without executing page script.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from lxml import html as lxml_html

from .html_blocks import normalize_text


_DART_HOSTS = {"dart.fss.or.kr", "englishdart.fss.or.kr"}
_COMPANY_ACTION = re.compile(
    r"openCorpInfoNew\(\s*['\"](?P<corp_code>[0-9]{8})['\"]",
    re.IGNORECASE,
)
_PAGE_ACTION = re.compile(
    r"(?:javascript:)?search\(\s*(?P<page>[0-9]+)\s*\)\s*;?",
    re.I,
)
_PDF_ACTION = re.compile(
    r"openPdfDownload\(\s*(?:['\"]https?://[^'\"]+['\"]\s*,\s*)?"
    r"['\"](?P<rcp_no>[0-9]{14})['\"]\s*,\s*"
    r"['\"](?P<dcm_no>[0-9]+)['\"]\s*\)",
    re.IGNORECASE,
)
_VIEW_DOC_ACTION = re.compile(
    r"viewDoc\(\s*['\"](?P<rcp_no>[0-9]{14})['\"]\s*,\s*"
    r"['\"](?P<dcm_no>[0-9]+)['\"]\s*,\s*"
    r"['\"](?P<ele_id>[0-9]+)['\"]\s*,\s*"
    r"['\"](?P<offset>[0-9]+)['\"]\s*,\s*"
    r"['\"](?P<length>[0-9]+)['\"]\s*,\s*"
    r"['\"](?P<dtd>[^'\"]*)['\"]",
    re.IGNORECASE,
)
_TREE_ASSIGNMENT = re.compile(
    r"(?P<node>node[0-9]+)\[['\"]"
    r"(?P<field>text|rcpNo|dcmNo|eleId|offset|length|dtd)"
    r"['\"]\]\s*=\s*(?P<quote>['\"])(?P<value>.*?)(?P=quote)\s*;",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class DartReplayLink:
    """A public DART continuation that can be fetched without page scripting."""

    url: str
    label: str
    resource_type: str = "web"
    relation: str = "script-discovered"


def _replace_query(url: str, **updates: str) -> str:
    parsed = urlsplit(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.update(updates)
    return urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment)
    )


def build_dart_company_search_url(
    company_name: str,
    *,
    page: int = 1,
    page_size: int = 100,
    start_date: str = "",
    end_date: str = "",
) -> str:
    """Build DART's keyless public company-disclosure GET request.

    Blank dates intentionally use DART's current public-search defaults.  A
    caller performing a historical study should pass explicit ``YYYYMMDD``
    bounds so the replay remains independent of those defaults.
    """

    company_name = normalize_text(company_name)
    if not company_name:
        raise ValueError("company_name must not be empty")
    if page < 1:
        raise ValueError("page must be positive")
    if page_size not in {15, 30, 50, 100}:
        raise ValueError("page_size must be one of 15, 30, 50, or 100")
    for field_name, value in (("start_date", start_date), ("end_date", end_date)):
        if value and not re.fullmatch(r"[0-9]{8}", value):
            raise ValueError(f"{field_name} must be YYYYMMDD or blank")
    query = urlencode(
        {
            "currentPage": str(page),
            "maxResults": str(page_size),
            "maxLinks": "10",
            "sort": "date",
            "series": "desc",
            "textCrpNm": company_name,
            "textCrpNm2": company_name,
            "textCrpCik": "",
            "startDate": start_date,
            "endDate": end_date,
            "option": "corp",
            "autoSearch": "Y",
            "autoSearchCorp": "Y",
            "businessCode": "all",
        }
    )
    return f"https://dart.fss.or.kr/dsab007/detailSearch.ax?{query}"


def _decode_js_string(value: str) -> str:
    try:
        return str(json.loads(f'"{value}"'))
    except (json.JSONDecodeError, TypeError):
        return value


def _viewer_url(match: re.Match[str], *, english: bool) -> str:
    query = urlencode(
        {
            "rcpNo": match.group("rcp_no"),
            "dcmNo": match.group("dcm_no"),
            "eleId": match.group("ele_id"),
            "offset": match.group("offset"),
            "length": match.group("length"),
            "dtd": match.group("dtd"),
        }
    )
    if english:
        return f"https://englishdart.fss.or.kr/report/eng/viewer.do?{query}"
    return f"https://dart.fss.or.kr/report/viewer.do?{query}"


def _tree_nodes(text: str) -> list[dict[str, str]]:
    """Parse repeated ``node1/node2`` assignments in linear time.

    DART reuses the same JavaScript variable names for every TOC entry, so a
    normal object parser cannot retain them.  Resetting on each ``text``
    assignment mirrors the page's own construction and avoids a large
    backtracking regex on multi-megabyte annual-report viewers.
    """

    required = {"text", "rcpNo", "dcmNo", "eleId", "offset", "length", "dtd"}
    active: dict[str, dict[str, str]] = {}
    completed: list[dict[str, str]] = []
    for match in _TREE_ASSIGNMENT.finditer(text):
        node = match.group("node").casefold()
        field = match.group("field")
        value = match.group("value")
        if field == "text":
            active[node] = {"text": value}
            continue
        record = active.get(node)
        if record is None:
            continue
        record[field] = value
        if field == "dtd" and required <= record.keys():
            completed.append(dict(record))
    return completed


def extract_dart_replay_links(
    body: bytes,
    content_type: str,
    base_url: str,
) -> list[DartReplayLink]:
    """Expose DART search, pagination, viewer, attachment and PDF continuations."""

    parsed_base = urlsplit(base_url)
    if parsed_base.hostname not in _DART_HOSTS or "html" not in content_type:
        return []
    try:
        encoding_match = re.search(r"charset=([a-z0-9._-]+)", content_type, re.I)
        parser = lxml_html.HTMLParser(
            encoding=encoding_match.group(1) if encoding_match else "utf-8"
        )
        document = lxml_html.fromstring(body, base_url=base_url, parser=parser)
    except (TypeError, ValueError):
        return []

    text = body.decode("utf-8", errors="replace")
    rows: dict[str, DartReplayLink] = {}

    def put(
        url: str,
        label: str,
        *,
        resource_type: str = "web",
        relation: str = "script-discovered",
    ) -> None:
        rows.setdefault(
            url,
            DartReplayLink(
                url=url,
                label=normalize_text(label)[:500],
                resource_type=resource_type,
                relation=relation,
            ),
        )

    # Existing official routes land on the public search shell.  Convert that
    # shell to the GET endpoint the site's own XHR uses, so a static fetcher can
    # obtain actual disclosures without Playwright or an OpenDART key.
    if parsed_base.path == "/dsab007/main.do":
        query = dict(parse_qsl(parsed_base.query, keep_blank_values=True))
        company_name = query.get("textCrpNm", "")
        if company_name:
            put(
                build_dart_company_search_url(company_name),
                f"DART disclosure results for {company_name}",
                relation="official-search-results",
            )

    # Search result rows already contain report anchors, but their own text
    # omits company and filing date.  Preserve the whole row as metadata for
    # issuer/date ranking and add a keyless company-profile URL.
    for anchor in document.xpath("//a[contains(@href, '/dsaf001/main.do?rcpNo=')]"):
        href = anchor.get("href", "")
        match = re.search(r"rcpNo=([0-9]{14})", href)
        if not match:
            continue
        row = anchor.xpath("ancestor::tr[1]")
        label = normalize_text(
            " ".join(row[0].itertext()) if row else " ".join(anchor.itertext())
        )
        put(
            f"https://englishdart.fss.or.kr/dsbh001/main.do?rcpNo={match.group(1)}",
            label,
            relation="official-filing",
        )
    for company_match in _COMPANY_ACTION.finditer(text):
        corp_code = company_match.group("corp_code")
        put(
            "https://dart.fss.or.kr/dsae001/selectPopup.ax?"
            + urlencode({"selectKey": corp_code}),
            f"DART company profile {corp_code}",
            relation="official-company-profile",
        )

    # DART pages use javascript:search(N), so materialize the same request with
    # only currentPage changed.  All original filters remain intact.
    if parsed_base.path == "/dsab007/detailSearch.ax":
        for anchor in document.xpath("//a[@href]"):
            match = _PAGE_ACTION.fullmatch(anchor.get("href", "").strip())
            if not match:
                continue
            page = match.group("page")
            put(
                _replace_query(base_url, currentPage=page),
                f"DART disclosure result page {page}",
                relation="pagination",
            )

    # Long reports expose their section offsets in JavaScript tree data.  The
    # viewer endpoint is a normal GET and returns the exact requested section.
    tree_urls: set[str] = set()
    for node in _tree_nodes(text):
        query = urlencode(
            {
                "rcpNo": node["rcpNo"],
                "dcmNo": node["dcmNo"],
                "eleId": node["eleId"],
                "offset": node["offset"],
                "length": node["length"],
                "dtd": node["dtd"],
            }
        )
        viewer_path = (
            "https://englishdart.fss.or.kr/report/eng/viewer.do"
            if parsed_base.hostname == "englishdart.fss.or.kr"
            else "https://dart.fss.or.kr/report/viewer.do"
        )
        url = f"{viewer_path}?{query}"
        tree_urls.add(url)
        put(
            url,
            _decode_js_string(node["text"]),
            relation="report-section",
        )
    for match in _VIEW_DOC_ACTION.finditer(text):
        url = _viewer_url(
            match,
            english=parsed_base.hostname == "englishdart.fss.or.kr",
        )
        if url not in tree_urls:
            put(url, "DART official filing body", relation="report-body")

    # Attachment selectors submit the same public viewer with an explicit
    # document number.  Fetching it exposes its own body sections and PDF link.
    for option in document.xpath("//select[@id='att']/option[@value]"):
        value = option.get("value", "")
        parameters = dict(parse_qsl(value, keep_blank_values=True))
        rcp_no = parameters.get("rcpNo", "")
        dcm_no = parameters.get("dcmNo", "")
        if not re.fullmatch(r"[0-9]{14}", rcp_no) or not dcm_no.isdigit():
            continue
        viewer_host = (
            "https://englishdart.fss.or.kr/dsbh001/main.do"
            if parsed_base.hostname == "englishdart.fss.or.kr"
            else "https://dart.fss.or.kr/dsaf001/main.do"
        )
        put(
            viewer_host + "?" + urlencode({"rcpNo": rcp_no, "dcmNo": dcm_no}),
            normalize_text(" ".join(option.itertext())) or "DART filing attachment",
            relation="attachment",
        )

    for match in _PDF_ACTION.finditer(text):
        put(
            "https://dart.fss.or.kr/pdf/download/main.do?"
            + urlencode(
                {
                    "rcp_no": match.group("rcp_no"),
                    "dcm_no": match.group("dcm_no"),
                }
            ),
            "DART official PDF download page",
            relation="pdf-download-page",
        )
    for anchor in document.xpath("//a[@href]"):
        href = anchor.get("href", "")
        if not href.startswith("/pdf/download/pdf.do?"):
            continue
        target = f"https://dart.fss.or.kr{href}"
        put(
            target,
            normalize_text(
                " ".join(anchor.xpath("ancestor::tr[1]//text()"))
            )
            or "DART official filing PDF",
            resource_type="pdf",
            relation="official-pdf",
        )
    return list(rows.values())
