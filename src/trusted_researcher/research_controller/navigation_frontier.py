"""Rank post-fetch links for bounded, auditable research navigation."""

from __future__ import annotations

import json
import re
from typing import Any, Iterable
from urllib.parse import unquote, urlsplit

from lxml import html as lxml_html

from ..acquisition.document_links import extract_document_links
from ..source_quality.classification import registrable_domain
from .contracts import NavigationLead, QueryIntent
from .temporal import TemporalRequirement, text_matches_target


_WORD = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]+", re.IGNORECASE)
_YEAR = re.compile(r"(?<!\d)(20\d{2})(?!\d)")
_LOW_VALUE = re.compile(
    r"/(?:login|signin|signup|careers?|contact|cookie|brand|account|cart|jobs?)(?:[-_/]|$)",
    re.IGNORECASE,
)
_DOCUMENT_TERMS = {
    "annual report", "annual-report", "financial", "finance", "financial report", "financial statements",
    "results", "investor", "download", "filing", "report", "whitepaper",
    "年报", "年度报告", "财务报告", "财务报表", "业绩报告", "下载", "公告",
}
_STRUCTURE_TERMS = {
    "archive", "history", "changelog", "version", "sitemap", "rss", "feed", "api",
    "归档", "历史", "版本", "更新", "站点地图",
}
_LATEST_TERMS = {"latest", "current", "new", "updated", "最新", "当前", "更新"}

_GENERIC_TOPIC_TERMS = {
    "annual report", "report", "pdf", "official", "financial", "document", "download",
    "\u5e74\u62a5", "\u5e74\u5ea6\u62a5\u544a", "\u62a5\u544a", "\u5b98\u65b9", "\u8d22\u52a1", "\u6587\u6863", "\u4e0b\u8f7d",
}
_SHARE_HOSTS = {
    "facebook.com", "twitter.com", "x.com", "qzone.qq.com", "sns.qzone.qq.com",
    "service.weibo.com", "linkedin.com", "telegram.me", "pinterest.com",
}
_WEAK_DIRECT_TOPIC_TERMS = {
    "pdf", "official", "report", "document", "download",
    "\u5b98\u65b9", "\u62a5\u544a", "\u5831\u544a", "\u6587\u6863", "\u6587\u4ef6", "\u4e0b\u8f7d", "\u4e0b\u8f09",
}
_OFFICIAL_DISCLOSURE_DOMAINS = {
    "sse.com.cn",
    "szse.cn",
    "bse.cn",
    "hkexnews.hk",
    "sec.gov",
    "krx.co.kr",
    "fss.or.kr",
}
_OFFICIAL_CONTINUATION_RELATIONS = {
    "official-search-results",
    "official-filing",
    "official-company-profile",
    "pagination",
    "report-section",
    "report-body",
    "attachment",
    "pdf-download-page",
    "official-pdf",
    "script-discovered",
}


def _tokens(value: str) -> set[str]:
    return {item.casefold() for item in _WORD.findall(unquote(value))}


def _contains_term(value: str, terms: Iterable[str]) -> bool:
    lowered = unquote(value).casefold()
    return any(term.casefold() in lowered for term in terms)


def _phrase_match(phrase: str, value: str) -> bool:
    compact_phrase = re.sub(r"[^a-z0-9\u3400-\u9fff]+", "", phrase.casefold())
    compact_value = re.sub(r"[^a-z0-9\u3400-\u9fff]+", "", unquote(value).casefold())
    return bool(compact_phrase) and compact_phrase in compact_value


def _route_for(url: str, resource_type: str) -> str:
    path = urlsplit(url).path.casefold()
    if resource_type == "pdf" or path.endswith(".pdf"):
        return "pdf_extract_and_render"
    if resource_type == "structured" or path.endswith((".json", ".jsonl", ".xml")):
        return "safe_http_structured"
    if resource_type == "office":
        return "safe_http_then_ooxml_normalize"
    if path.endswith((".rss", ".atom")) or "feed" in path:
        return "safe_http_feed"
    return "safe_http_then_browser"


def _document_year(url: str, anchor_text: str) -> int | None:
    patterns = (
        re.compile(r"annual\s+report\s*(20\d{2})", re.I),
        re.compile(r"(20\d{2})\s*(?:\u5e74)?\s*(?:\u5e74\u5ea6\u62a5\u544a|\u5e74\u5ea6\u5831\u544a|\u5e74\u62a5|\u5e74\u5831)"),
        re.compile(r"(?:\u5e74\u5ea6\u62a5\u544a|\u5e74\u5ea6\u5831\u544a|\u5e74\u62a5|\u5e74\u5831)\s*(20\d{2})"),
    )
    for pattern in patterns:
        match = pattern.search(anchor_text)
        if match:
            return int(match.group(1))
    anchor_years = _YEAR.findall(anchor_text)
    if anchor_years:
        return int(anchor_years[-1])
    path_years = _YEAR.findall(unquote(urlsplit(url).path))
    return int(path_years[-1]) if path_years else None


def document_equivalence_key(url: str, anchor_text: str) -> str | None:
    """Group likely language/version siblings without claiming that they are identical."""

    combined = f"{unquote(urlsplit(url).path)} {anchor_text}".casefold()
    domain = registrable_domain(url)
    year_value = _document_year(url, anchor_text)
    year = str(year_value) if year_value is not None else "latest"
    if _contains_term(combined, _DOCUMENT_TERMS):
        report_kind = "annual-report" if _contains_term(combined, {"annual", "年报", "年度报告"}) else "report"
        return f"{report_kind}:{domain}:{year}"
    if urlsplit(url).path.casefold().endswith(".pdf"):
        stem = unquote(urlsplit(url).path.rsplit("/", 1)[-1]).rsplit(".", 1)[0]
        stem = re.sub(r"(?:[-_](?:en|zh|cn|english|chinese))$", "", stem, flags=re.I)
        stem = re.sub(r"[^a-z0-9\u3400-\u9fff]+", "-", stem.casefold()).strip("-")
        return f"pdf:{domain}:{year}:{stem[:80]}"
    return None


def rank_navigation_links(
    *,
    body: bytes,
    content_type: str,
    base_url: str,
    hop: int,
    query_ids: Iterable[str],
    dimension_ids: Iterable[str],
    intents: Iterable[QueryIntent],
    topic_keywords: Iterable[str],
    subject_domains: Iterable[str],
    document_identity_terms: Iterable[str] = (),
    temporal_requirement: TemporalRequirement,
    minimum_priority: float,
    limit: int,
) -> tuple[str | None, list[NavigationLead]]:
    """Return high-value links only; every lead still requires a normal guarded fetch."""

    extracted = extract_document_links(body, content_type, base_url, limit=500)
    source_domain = registrable_domain(base_url)
    configured_subjects = set(subject_domains)
    topic_keywords = tuple(topic_keywords)
    document_identity_terms = tuple(
        term.casefold().strip() for term in document_identity_terms if term.strip()
    )
    keyword_tokens = set().union(*(_tokens(item) for item in topic_keywords)) if topic_keywords else set()
    specific_keywords = tuple(
        keyword.casefold()
        for keyword in topic_keywords
        if keyword.casefold() not in _GENERIC_TOPIC_TERMS
        and len(re.sub(r"\s+", "", keyword)) >= 3
        and not keyword.strip().isdigit()
    )
    temporal_entity = (temporal_requirement.entity or "").casefold().strip()
    rows: list[NavigationLead] = []
    for link in extracted["links"]:
        url = link["url"]
        path = urlsplit(url).path
        # Large audio/video assets are not a useful continuation route for a
        # textual/document research target.  Image assets are handled through
        # the image vertical; modern Office files remain visible for the
        # deterministic OOXML normalizer.
        if link["resource_type"] == "media":
            continue
        if _LOW_VALUE.search(path):
            continue
        target_domain = registrable_domain(url)
        if any(
            target_domain == domain or target_domain.endswith(f".{domain}")
            for domain in _SHARE_HOSTS
        ):
            continue
        combined = f"{url} {link['anchor_text']}"
        tokens = _tokens(combined)
        same_site = target_domain == source_domain
        official = any(
            target_domain == domain or target_domain.endswith(f".{domain}")
            for domain in configured_subjects
        )
        source_official = any(
            source_domain == domain or source_domain.endswith(f".{domain}")
            for domain in configured_subjects
        )
        is_canonical = extracted["canonical_url"] == url
        is_pdf = link["resource_type"] == "pdf"
        is_office = link["resource_type"] == "office"
        is_structured = link["resource_type"] == "structured" or path.casefold().endswith(
            (".xml", ".rss", ".atom")
        )
        link_relations = set(link.get("rel", []))
        official_disclosure_domain = (
            source_domain in _OFFICIAL_DISCLOSURE_DOMAINS
            and target_domain in _OFFICIAL_DISCLOSURE_DOMAINS
        )
        is_exchange_disclosure = bool(
            (
                target_domain == "krx.co.kr"
                and "/common/disclsviewer.do" in path.casefold()
                and "method=searchinitinfo" in url.casefold()
            )
            or (
                official_disclosure_domain
                and link_relations & _OFFICIAL_CONTINUATION_RELATIONS
            )
        )
        is_document = is_pdf or is_office or _contains_term(combined, _DOCUMENT_TERMS)
        is_structure = is_structured or _contains_term(combined, _STRUCTURE_TERMS)
        topic_overlap = bool(tokens & keyword_tokens) or any(
            keyword.casefold() in combined.casefold() for keyword in topic_keywords
        )
        direct_topic_match = any(
            _phrase_match(keyword, combined)
            for keyword in topic_keywords
            if keyword.casefold() not in _WEAK_DIRECT_TOPIC_TERMS
            and keyword.casefold() != temporal_entity
            and len(re.sub(r"\s+", "", keyword)) >= 2
        )
        specific_match = any(
            _phrase_match(keyword, combined)
            for keyword in specific_keywords
            if keyword != temporal_entity
        )
        target_match = text_matches_target(combined, temporal_requirement)
        document_identity_match = any(
            _phrase_match(term, combined) for term in document_identity_terms
        )

        if (is_pdf or is_office) and not (
            target_match or direct_topic_match or is_exchange_disclosure
        ):
            continue
        if (
            (is_pdf or is_office)
            and document_identity_terms
            and not (
                target_match or document_identity_match or is_exchange_disclosure
            )
        ):
            # Generic filing words occur on exchange pages for hundreds of
            # unrelated issuers. Sharing the exchange domain is not identity.
            continue

        if configured_subjects:
            if not (
                official or source_official or target_match or is_exchange_disclosure
            ):
                continue
        elif (is_document or is_structure) and not (
            specific_match or target_match or is_exchange_disclosure
        ):
            continue

        if is_canonical:
            relation, score = "canonical", 96.0
        elif target_match:
            relation, score = "target_event", 94.0
        elif is_exchange_disclosure:
            relation, score = "official_exchange_disclosure", 96.0
        elif is_document and _contains_term(combined, {"annual", "年报", "年度报告"}):
            relation, score = "annual_report", 92.0
        elif is_pdf or is_office:
            relation, score = "document_download", 84.0
        elif (
            (same_site or official)
            and _contains_term(path, {"/news", "/article"})
            and _contains_term(combined, _LATEST_TERMS)
        ):
            relation, score = "news_hub", 90.0
        elif is_document and (same_site or official):
            if _contains_term(
                combined,
                {
                    "financial", "finance", "annual", "annual report",
                    "\u5e74\u62a5", "\u5e74\u5831", "\u5e74\u5ea6\u62a5\u544a", "\u5e74\u5ea6\u5831\u544a", "\u8d22\u52a1", "\u8ca1\u52d9",
                },
            ):
                relation, score = "document_hub", 96.0
            else:
                relation, score = "related_document_page", 70.0
        elif is_structure and _contains_term(
            combined, {"history", "changelog", "version", "archive", "历史", "版本", "更新"}
        ):
            relation, score = "version_history", 86.0
        elif is_structure:
            relation, score = "site_structure", 80.0
        elif same_site and topic_overlap:
            relation, score = "same_site_topic", 72.0
        elif official and topic_overlap:
            relation, score = "official_topic", 70.0
        elif topic_overlap:
            relation, score = "external_reference", 60.0
        else:
            continue

        reasons = [relation]
        if same_site:
            score += 3.0
            reasons.append("same_registrable_domain")
        if official:
            score += 2.0
            reasons.append("configured_subject_domain")
        if topic_overlap:
            score += 4.0
            reasons.append("topic_keyword_overlap")
        if specific_match:
            score += 3.0
            reasons.append("specific_entity_or_topic_match")
        if document_identity_match:
            score += 5.0
            reasons.append("requested_document_identity_match")
        if target_match:
            score += 2.0
            reasons.append("exact_temporal_target")
        if _contains_term(combined, _LATEST_TERMS):
            score += 1.0
            reasons.append("freshness_signal")
        krx_acceptance = re.search(r"[?&]acptNo=(20\d{6})\d+", url, re.IGNORECASE)
        if krx_acceptance:
            # KIND acceptance numbers start with the filing date.  A small,
            # bounded tie-breaker keeps the newest official disclosure ahead
            # without overpowering relevance and source-role scoring.
            score += (int(krx_acceptance.group(1)) - 20_000_000) / 100_000_000
            reasons.append("krx_acceptance_date_recency")
        score = min(round(score, 3), 100.0)
        if score < minimum_priority:
            continue
        rows.append(
            NavigationLead(
                url=url,
                from_url=base_url,
                hop=hop,
                anchor_text=link["anchor_text"],
                relation=relation,
                resource_type=link["resource_type"],
                recommended_route=_route_for(url, link["resource_type"]),
                priority=score,
                reasons=reasons,
                dimension_ids=sorted(set(dimension_ids)),
                query_ids=sorted(set(query_ids)),
                intents=sorted(set(intents), key=lambda item: item.value),
                topic_keywords=sorted(set(topic_keywords)),
                document_equivalence_key=document_equivalence_key(url, link["anchor_text"]),
                document_year=_document_year(url, link["anchor_text"]),
            )
        )
    def navigation_sort_key(item: NavigationLead) -> tuple[float, int, str]:
        acceptance = re.search(r"[?&]acptNo=(20\d{8,18})", item.url, re.IGNORECASE)
        acceptance_order = int(acceptance.group(1)) if acceptance else 0
        return (-item.priority, -acceptance_order, item.url)

    rows.sort(key=navigation_sort_key)
    return extracted["canonical_url"], rows[:limit]


def extract_publication_metadata(body: bytes, content_type: str) -> dict[str, str | None]:
    """Extract explicit page dates; no date is inferred from retrieval time."""

    result: dict[str, str | None] = {"published_at": None, "updated_at": None}
    if "html" not in content_type:
        return result
    try:
        document = lxml_html.fromstring(body)
    except (TypeError, ValueError):
        return result
    published_names = {"article:published_time", "datepublished", "pubdate", "publishdate"}
    updated_names = {"article:modified_time", "datemodified", "lastmod", "last-modified"}
    for element in document.xpath("//meta[@content]"):
        name = (element.get("property") or element.get("name") or element.get("itemprop") or "").casefold()
        value = (element.get("content") or "").strip()
        if value and name in published_names and not result["published_at"]:
            result["published_at"] = value
        if value and name in updated_names and not result["updated_at"]:
            result["updated_at"] = value
    for element in document.xpath("//time[@datetime]"):
        value = (element.get("datetime") or "").strip()
        if value and not result["published_at"]:
            result["published_at"] = value
            break
    for element in document.xpath("//script[@type='application/ld+json']/text()"):
        try:
            value: Any = json.loads(element)
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        stack = value if isinstance(value, list) else [value]
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, dict):
                if not result["published_at"] and isinstance(item.get("datePublished"), str):
                    result["published_at"] = item["datePublished"]
                if not result["updated_at"] and isinstance(item.get("dateModified"), str):
                    result["updated_at"] = item["dateModified"]
                stack.extend(value for value in item.values() if isinstance(value, (dict, list)))
    return result
