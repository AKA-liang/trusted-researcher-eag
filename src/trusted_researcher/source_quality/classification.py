"""Transparent, conservative source classification rules."""

from __future__ import annotations

from datetime import date
from urllib.parse import urlsplit

from publicsuffix2 import get_sld

from .contracts import (
    ConflictRisk,
    DomainPolicy,
    EvidenceDirectness,
    Independence,
    PublisherRelationship,
    ReviewStatus,
    SourceAssessment,
    SourceObservation,
    SourceType,
    assess_timeliness,
)


COMMUNITY_DOMAINS = {
    "dev.to",
    "github.com",
    "linkedin.com",
    "medium.com",
    "news.ycombinator.com",
    "reddit.com",
    "stackoverflow.com",
}
ACADEMIC_DOMAINS = {
    "acm.org",
    "arxiv.org",
    "doi.org",
    "ieee.org",
    "nature.com",
    "semanticscholar.org",
    "springer.com",
}
PRESS_RELEASE_DOMAINS = {"businesswire.com", "globenewswire.com", "prnewswire.com"}
KNOWN_INDEPENDENT_MEDIA_DOMAINS = {
    "36kr.com",
    "ajudaily.com",
    "apnews.com",
    "bloomberg.com",
    "caixin.com",
    "cnbc.com",
    "ft.com",
    "reuters.com",
    "wsj.com",
    "yahoo.com",
}
POLICY_PATH_TERMS = (
    "/privacy",
    "/security",
    "/terms",
    "/trust",
    "/data-use",
    "/legal",
    "/dpa",
)
SEO_TITLE_TERMS = (
    "best ",
    "complete guide",
    "real monthly cost",
    "review 202",
    "the truth about",
    "worth it",
    "which ai coding tool wins",
)
SEO_PATH_TERMS = ("/best-", "/reviews", "/review/", "-review", "/tutorial", "/alternatives")


def registrable_domain(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    return (get_sld(host) or host).lower()


def domain_matches(domain: str, configured: set[str]) -> bool:
    return any(domain == item or domain.endswith(f".{item}") for item in configured)


def _generic_directness(observation: SourceObservation, source_type: SourceType) -> EvidenceDirectness:
    if observation.discovery_only:
        return EvidenceDirectness.LEAD_ONLY
    if source_type in {
        SourceType.OFFICIAL_PRODUCT,
        SourceType.OFFICIAL_POLICY,
        SourceType.GOVERNMENT,
        SourceType.REGULATORY_FILING,
        SourceType.ACADEMIC,
    }:
        return EvidenceDirectness.PRIMARY
    if source_type in {
        SourceType.INDEPENDENT_JOURNALISM,
        SourceType.INDEPENDENT_ANALYSIS,
        SourceType.VENDOR_MARKETING,
        SourceType.COMPETITOR_CONTENT,
        SourceType.COMMUNITY,
    }:
        return EvidenceDirectness.SECONDARY
    if source_type in {SourceType.PRESS_RELEASE_SYNDICATION, SourceType.SEO_AGGREGATOR}:
        return EvidenceDirectness.TERTIARY
    return EvidenceDirectness.UNKNOWN


def classify_source(
    observation: SourceObservation,
    policy: DomainPolicy,
    *,
    as_of: date | None = None,
) -> SourceAssessment:
    """Classify obvious cases and route ambiguous sources to human review."""

    domain = registrable_domain(observation.url)
    host = (urlsplit(observation.url).hostname or "").lower()
    path = urlsplit(observation.url).path.lower()
    title = observation.title.lower()
    reasons: list[str] = []

    if domain_matches(domain, policy.subject_domains):
        is_policy = host.startswith("trust.") or any(term in path for term in POLICY_PATH_TERMS) or any(
            term in title for term in ("privacy", "security", "terms", "data governance")
        )
        source_type = SourceType.OFFICIAL_POLICY if is_policy else SourceType.OFFICIAL_PRODUCT
        independence = Independence.FIRST_PARTY
        relationship = PublisherRelationship.SUBJECT
        conflict = ConflictRisk.HIGH
        confidence = 0.99
        needs_review = False
        reasons.append("publisher_domain_matches_research_subject")
        reasons.append("official_policy_path_or_title" if is_policy else "official_product_material")
    elif domain_matches(domain, policy.competitor_domains):
        source_type = SourceType.COMPETITOR_CONTENT
        independence = Independence.INTERESTED_THIRD_PARTY
        relationship = PublisherRelationship.COMPETITOR
        conflict = ConflictRisk.HIGH
        confidence = 0.98
        needs_review = False
        reasons.append("publisher_domain_is_configured_competitor")
    elif domain_matches(domain, policy.vendor_marketing_domains):
        source_type = SourceType.VENDOR_MARKETING
        independence = Independence.INTERESTED_THIRD_PARTY
        relationship = PublisherRelationship.COMMERCIAL_VENDOR
        conflict = ConflictRisk.HIGH
        confidence = 0.97
        needs_review = False
        reasons.append("publisher_domain_is_configured_commercial_vendor")
    elif domain_matches(domain, policy.seo_aggregator_domains):
        source_type = SourceType.SEO_AGGREGATOR
        independence = Independence.INTERESTED_THIRD_PARTY
        relationship = PublisherRelationship.COMMERCIAL_VENDOR
        conflict = ConflictRisk.MEDIUM
        confidence = 0.96
        needs_review = False
        reasons.extend(
            [
                "publisher_domain_is_configured_seo_or_aggregator",
                "traffic_lead_generation_or_affiliate_incentive_is_material",
            ]
        )
    elif domain in PRESS_RELEASE_DOMAINS:
        source_type = SourceType.PRESS_RELEASE_SYNDICATION
        independence = Independence.INTERESTED_THIRD_PARTY
        relationship = PublisherRelationship.MEDIA
        conflict = ConflictRisk.HIGH
        confidence = 0.98
        needs_review = False
        reasons.append("known_press_release_syndication_domain")
    elif host.endswith(".gov") or ".gov." in host or domain in {"europa.eu", "sec.gov"}:
        source_type = SourceType.REGULATORY_FILING if domain == "sec.gov" or "filing" in path else SourceType.GOVERNMENT
        independence = Independence.INDEPENDENT
        relationship = PublisherRelationship.GOVERNMENT
        conflict = ConflictRisk.NONE
        confidence = 0.98
        needs_review = False
        reasons.append("government_or_regulatory_domain")
    elif domain in ACADEMIC_DOMAINS or host.endswith(".edu") or ".edu." in host:
        source_type = SourceType.ACADEMIC
        independence = Independence.UNKNOWN
        relationship = PublisherRelationship.ACADEMIC
        conflict = ConflictRisk.UNKNOWN
        confidence = 0.93
        needs_review = True
        reasons.extend(["academic_publisher_or_education_domain", "funding_and_author_conflicts_not_verified"])
    elif domain in COMMUNITY_DOMAINS:
        source_type = SourceType.COMMUNITY
        independence = Independence.COMMUNITY
        relationship = PublisherRelationship.COMMUNITY
        conflict = ConflictRisk.UNKNOWN
        confidence = 0.97
        needs_review = False
        reasons.append("community_or_self_publishing_platform")
    elif domain in KNOWN_INDEPENDENT_MEDIA_DOMAINS or domain_matches(
        domain, policy.independent_media_domains
    ):
        source_type = SourceType.INDEPENDENT_JOURNALISM
        independence = Independence.INDEPENDENT
        relationship = PublisherRelationship.MEDIA
        conflict = ConflictRisk.LOW
        confidence = 0.95
        needs_review = False
        reasons.append(
            "publisher_domain_is_known_independent_media"
            if domain in KNOWN_INDEPENDENT_MEDIA_DOMAINS
            else "publisher_domain_is_configured_independent_media"
        )
    else:
        seo_signals = sum(term in title for term in SEO_TITLE_TERMS) + sum(term in path for term in SEO_PATH_TERMS)
        if seo_signals >= 2:
            source_type = SourceType.SEO_AGGREGATOR
            conflict = ConflictRisk.MEDIUM
            confidence = 0.78
            reasons.append("multiple_seo_or_affiliate_style_title_and_path_signals")
        else:
            source_type = SourceType.INDEPENDENT_ANALYSIS
            conflict = ConflictRisk.UNKNOWN
            confidence = 0.55
            reasons.append("unrecognized_publisher_with_analysis_style_page")
        independence = Independence.UNKNOWN
        relationship = PublisherRelationship.UNKNOWN
        needs_review = True
        reasons.append("publisher_ownership_and_incentives_not_verified")

    if observation.discovery_only:
        reasons.append("discovery_metadata_only_not_admissible_as_evidence")

    return SourceAssessment(
        source_type=source_type,
        evidence_directness=_generic_directness(observation, source_type),
        independence=independence,
        publisher_relationship=relationship,
        timeliness=assess_timeliness(
            published_at=observation.published_at,
            updated_at=observation.updated_at,
            as_of=as_of,
        ),
        conflict_risk=conflict,
        classification_confidence=confidence,
        reasons=reasons,
        review_status=ReviewStatus.PENDING if needs_review else ReviewStatus.CONFIRMED,
        needs_review=needs_review,
    )
