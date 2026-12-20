"""Static-first acquisition router with an evidence-usability browser fallback."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

import httpx

from .browser_fetcher import BrowserPage
from .contracts import RenderMode
from .html_blocks import parse_html_blocks
from .http_fetcher import FetchFailure, FetchedPage, SafeHTTPFetcher
from .representations import alternate_representation_urls
from .text_blocks import parse_text_blocks


_ASSESSMENT_ARTIFACT_ID = UUID("00000000-0000-0000-0000-000000000000")


class BrowserFetcher(Protocol):
    fetcher_version: str

    async def fetch(self, url: str) -> BrowserPage: ...


@dataclass(frozen=True, slots=True)
class EvidenceAssessment:
    evidence_usable: bool
    block_count: int
    normalized_character_count: int
    reason: str | None


@dataclass(frozen=True, slots=True)
class AcquisitionAttempt:
    render_mode: RenderMode
    fetcher: str
    fetcher_version: str
    page: FetchedPage | BrowserPage
    assessment: EvidenceAssessment


@dataclass(frozen=True, slots=True)
class AcquisitionResult:
    selected: AcquisitionAttempt
    attempts: tuple[AcquisitionAttempt, ...]
    fallback_reason: str | None


class AcquisitionFailure(FetchFailure):
    """A failed routed acquisition that retains every completed attempt."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        attempts: tuple[AcquisitionAttempt, ...],
        attempt_errors: tuple[dict[str, str | int | None], ...] = (),
    ) -> None:
        super().__init__(code, message)
        self.attempts = attempts
        self.attempt_errors = attempt_errors


def assess_evidence_usability(
    body: bytes,
    *,
    content_type: str,
    source_url: str,
    minimum_characters: int = 80,
) -> EvidenceAssessment:
    normalized_type = content_type.split(";", 1)[0].strip().casefold()
    stripped = body.lstrip()
    # The router only decides whether downstream deterministic extractors can
    # consume a representation.  It must not reject a browser-recovered PDF or
    # a structured/Office response merely because it is not HTML text.
    if normalized_type == "application/pdf" or stripped.startswith(b"%PDF-"):
        if stripped.startswith(b"%PDF-"):
            return EvidenceAssessment(True, 1, 0, None)
        return EvidenceAssessment(False, 0, 0, "invalid_pdf_signature")
    if normalized_type in {
        "application/json",
        "application/xml",
        "text/xml",
        "application/rss+xml",
        "application/atom+xml",
    } or normalized_type.endswith("+json"):
        return EvidenceAssessment(bool(body.strip()), 1 if body.strip() else 0, 0, None if body.strip() else "empty_structured_document")
    if normalized_type in {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    }:
        return EvidenceAssessment(bool(body), 1 if body else 0, 0, None if body else "empty_office_document")
    lowered_prefix = body[:32_000].lower()
    challenge_markers = (
        b"acw_sc__v2",
        b"captcha",
        b"cf-chl-",
        b"challenge-platform",
        b"document.location.reload",
    )
    if any(marker in lowered_prefix for marker in challenge_markers):
        return EvidenceAssessment(False, 0, 0, "anti_bot_challenge")
    try:
        if "html" in content_type:
            blocks = parse_html_blocks(body, source_id=source_url, artifact_id=_ASSESSMENT_ARTIFACT_ID)
        elif content_type.startswith("text/"):
            blocks = parse_text_blocks(
                body,
                source_id=source_url,
                artifact_id=_ASSESSMENT_ARTIFACT_ID,
                content_type=content_type,
            )
        else:
            return EvidenceAssessment(False, 0, 0, f"unsupported_content_type:{content_type}")
    except (TypeError, ValueError):
        return EvidenceAssessment(False, 0, 0, "html_parse_failed")
    characters = sum(len(block.normalized_text) for block in blocks)
    if not blocks:
        reason = "no_evidence_blocks"
    elif characters < minimum_characters:
        reason = "insufficient_evidence_text"
    else:
        reason = None
    return EvidenceAssessment(reason is None, len(blocks), characters, reason)


class ContentFetcherRouter:
    def __init__(
        self,
        static_fetcher: SafeHTTPFetcher,
        browser_fetcher: BrowserFetcher | None,
        *,
        browser_on_transport_error: bool = True,
        max_browser_attempts: int = 2,
    ) -> None:
        self.static_fetcher = static_fetcher
        self.browser_fetcher = browser_fetcher
        self.browser_on_transport_error = browser_on_transport_error
        if max_browser_attempts < 1:
            raise ValueError("max_browser_attempts must be at least one")
        self.max_browser_attempts = max_browser_attempts

    async def _fetch_alternate(
        self, url: str, attempts: list[AcquisitionAttempt]
    ) -> AcquisitionAttempt | None:
        for alternate_url in alternate_representation_urls(url):
            try:
                page = await self.static_fetcher.fetch(alternate_url)
            except (FetchFailure, httpx.HTTPError):
                continue
            assessment = assess_evidence_usability(
                page.body, content_type=page.content_type, source_url=page.final_url
            )
            attempt = AcquisitionAttempt(
                render_mode=RenderMode.HTTP,
                fetcher="safe_http_alternate_representation",
                fetcher_version=httpx.__version__,
                page=page,
                assessment=assessment,
            )
            attempts.append(attempt)
            if assessment.evidence_usable:
                return attempt
        return None

    async def fetch(self, url: str, *, force_browser: bool = False) -> AcquisitionResult:
        attempts: list[AcquisitionAttempt] = []
        fallback_reason: str | None = "forced_browser" if force_browser else None
        if not force_browser:
            try:
                static_page = await self.static_fetcher.fetch(url)
            except FetchFailure as error:
                if error.code == "robots_denied":
                    alternate = await self._fetch_alternate(url, attempts)
                    if alternate is not None:
                        return AcquisitionResult(
                            selected=alternate,
                            attempts=tuple(attempts),
                            fallback_reason="primary_robots_denied;alternate_representation",
                        )
                if (
                    self.browser_fetcher is None
                    or error.code != "http_error"
                    or (
                        error.status_code not in {401, 403, 404, 408, 425, 429}
                        and (error.status_code is None or error.status_code < 500)
                    )
                ):
                    raise
                fallback_reason = f"static_http_error:{error.status_code}"
            except httpx.TransportError as error:
                if not self.browser_on_transport_error or self.browser_fetcher is None:
                    raise
                fallback_reason = f"static_transport_error:{type(error).__name__}"
            else:
                assessment = assess_evidence_usability(
                    static_page.body,
                    content_type=static_page.content_type,
                    source_url=static_page.final_url,
                )
                static_attempt = AcquisitionAttempt(
                    render_mode=RenderMode.HTTP,
                    fetcher="safe_http",
                    fetcher_version=httpx.__version__,
                    page=static_page,
                    assessment=assessment,
                )
                attempts.append(static_attempt)
                if assessment.evidence_usable:
                    return AcquisitionResult(selected=static_attempt, attempts=tuple(attempts), fallback_reason=None)
                fallback_reason = assessment.reason

            alternate = await self._fetch_alternate(url, attempts)
            if alternate is not None:
                return AcquisitionResult(
                    selected=alternate,
                    attempts=tuple(attempts),
                    fallback_reason=f"{fallback_reason or 'primary_representation_unavailable'};alternate_representation",
                )

        if self.browser_fetcher is None:
            raise FetchFailure("browser_required", f"static evidence unusable: {fallback_reason}")
        browser_errors: list[dict[str, str | int | None]] = []
        final_browser_reason = "browser did not return evidence"
        final_browser_code = "evidence_unusable"
        for browser_attempt_number in range(1, self.max_browser_attempts + 1):
            try:
                browser_page = await self.browser_fetcher.fetch(url)
            except FetchFailure as error:
                retryable = error.code in {
                    "browser_timeout",
                    "browser_error",
                    "browser_no_response",
                    "browser_invalid_final_url",
                } or (
                    error.code == "http_error"
                    and error.status_code is not None
                    and (error.status_code == 429 or error.status_code >= 500)
                )
                if not retryable:
                    raise
                browser_errors.append(
                    {
                        "attempt_no": browser_attempt_number,
                        "code": error.code,
                        "status_code": error.status_code,
                        "error": str(error),
                    }
                )
                final_browser_code = error.code
                final_browser_reason = str(error)
                if browser_attempt_number < self.max_browser_attempts:
                    continue
                break
            browser_assessment = assess_evidence_usability(
                browser_page.body,
                content_type=browser_page.content_type,
                source_url=browser_page.final_url,
            )
            browser_attempt = AcquisitionAttempt(
                render_mode=RenderMode.BROWSER,
                fetcher="safe_playwright",
                fetcher_version=self.browser_fetcher.fetcher_version,
                page=browser_page,
                assessment=browser_assessment,
            )
            attempts.append(browser_attempt)
            if browser_assessment.evidence_usable:
                return AcquisitionResult(
                    selected=browser_attempt, attempts=tuple(attempts), fallback_reason=fallback_reason
                )
            final_browser_reason = str(browser_assessment.reason)
        alternate = await self._fetch_alternate(url, attempts)
        if alternate is not None:
            return AcquisitionResult(
                selected=alternate,
                attempts=tuple(attempts),
                fallback_reason=f"{fallback_reason or 'browser_evidence_unusable'};alternate_representation",
            )
        raise AcquisitionFailure(
            final_browser_code,
            f"browser acquisition failed after {self.max_browser_attempts} attempts: {final_browser_reason}",
            attempts=tuple(attempts),
            attempt_errors=tuple(browser_errors),
        )
