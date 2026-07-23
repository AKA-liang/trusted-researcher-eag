"""Bounded, robots-aware HTTP fetcher for allowlisted public web pages."""

from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from .security import (
    HostResolver,
    URLGuardPolicy,
    URLSecurityError,
    resolve_and_validate_host,
    validate_url_syntax,
)
from .urls import normalize_url


USER_AGENT = "TrustedResearcherBot/0.1"
COMPATIBILITY_USER_AGENT = "curl-compatible TrustedResearcherBot/0.1"


def _robots_pattern(pattern: str) -> re.Pattern[str]:
    anchored = pattern.endswith("$")
    value = pattern[:-1] if anchored else pattern
    expression = re.escape(value).replace(r"\*", ".*")
    return re.compile(f"^{expression}{'$' if anchored else ''}")


def robots_can_fetch(body: bytes | str, user_agent: str, url: str) -> bool:
    """Evaluate robots groups including the commonly deployed ``*`` and ``$`` syntax."""

    source = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body
    groups: list[tuple[list[str], list[tuple[str, str]]]] = []
    agents: list[str] = []
    rules: list[tuple[str, str]] = []
    saw_rule = False

    def emit() -> None:
        nonlocal agents, rules, saw_rule
        if agents:
            groups.append((agents, rules))
        agents = []
        rules = []
        saw_rule = False

    for raw_line in source.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        field, value = (part.strip() for part in line.split(":", 1))
        field = field.casefold()
        if field == "user-agent":
            if saw_rule:
                emit()
            agents.append(value.casefold())
        elif field in {"allow", "disallow"} and agents:
            saw_rule = True
            if value or field == "allow":
                rules.append((field, value))
    emit()

    lowered_agent = user_agent.casefold()
    matched: list[tuple[int, list[tuple[str, str]]]] = []
    for group_agents, group_rules in groups:
        specificity = max(
            (
                0 if token == "*" else len(token)
                for token in group_agents
                if token == "*" or token in lowered_agent
            ),
            default=-1,
        )
        if specificity >= 0:
            matched.append((specificity, group_rules))
    if not matched:
        return True
    best_specificity = max(item[0] for item in matched)
    applicable = [rule for specificity, group_rules in matched if specificity == best_specificity for rule in group_rules]
    parts = urlsplit(url)
    target = parts.path or "/"
    if parts.query:
        target += f"?{parts.query}"
    matching: list[tuple[int, bool]] = []
    for directive, pattern in applicable:
        if directive == "disallow" and not pattern:
            continue
        if _robots_pattern(pattern).search(target):
            rule_length = len(pattern.rstrip("$").replace("*", ""))
            matching.append((rule_length, directive == "allow"))
    if not matching:
        return True
    longest = max(item[0] for item in matching)
    return any(allowed for length, allowed in matching if length == longest)


def domain_is_allowed(host: str, allowed_domains: set[str]) -> bool:
    normalized = host.lower().rstrip(".")
    return any(normalized == domain or normalized.endswith(f".{domain}") for domain in allowed_domains)


@dataclass(frozen=True, slots=True)
class RobotsCheck:
    robots_url: str
    decision: str
    status_code: int | None
    body: bytes


@dataclass(frozen=True, slots=True)
class FetchedPage:
    requested_url: str
    final_url: str
    redirect_chain: tuple[str, ...]
    status_code: int
    content_type: str
    body: bytes
    sha256: str
    robots: RobotsCheck


class FetchFailure(RuntimeError):
    def __init__(self, code: str, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class SafeHTTPFetcher:
    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        allowed_domains: set[str],
        max_bytes: int = 5_000_000,
        max_redirects: int = 5,
        max_transient_retries: int = 1,
        max_request_seconds: float = 30.0,
        resolver: HostResolver = resolve_and_validate_host,
        progress_callback: Callable[[str, dict[str, object]], None] | None = None,
    ) -> None:
        self.client = client
        self.allowed_domains = {domain.lower().rstrip(".") for domain in allowed_domains}
        self.max_bytes = max_bytes
        self.max_redirects = max_redirects
        self.max_transient_retries = max_transient_retries
        if max_request_seconds <= 0:
            raise ValueError("max_request_seconds must be positive")
        self.max_request_seconds = max_request_seconds
        self.resolver = resolver
        self.progress_callback = progress_callback
        self._robots: dict[str, RobotsCheck] = {}
        self.request_trace: list[dict[str, object]] = []

    def _progress(self, phase: str, **detail: object) -> None:
        if self.progress_callback is not None:
            self.progress_callback(phase, detail)

    async def _validate(self, url: str) -> None:
        host = urlsplit(url).hostname or ""
        if not domain_is_allowed(host, self.allowed_domains):
            raise FetchFailure("domain_not_allowed", f"domain is outside task allowlist: {host}")
        try:
            validated_host, port = validate_url_syntax(url)
            await self.resolver(validated_host, port, URLGuardPolicy())
            self._progress("network_target_validated", url=url, host=validated_host)
        except URLSecurityError as error:
            raise FetchFailure("url_security", str(error)) from error

    async def _request_bytes(
        self,
        url: str,
        limit: int,
        *,
        user_agent: str,
        request_headers: dict[str, str] | None = None,
    ) -> tuple[httpx.Response, bytes]:
        await self._validate(url)
        chunks: list[bytes] = []
        total = 0
        response: httpx.Response | None = None
        self._progress("http_request_started", url=url, byte_count=0)
        try:
            async with asyncio.timeout(self.max_request_seconds):
                headers = {
                    "User-Agent": user_agent,
                    "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.1",
                }
                for key, value in (request_headers or {}).items():
                    if key.casefold() in {"cookie", "referer", "accept"} and value:
                        headers[key] = value
                async with self.client.stream(
                    "GET",
                    url,
                    headers=headers,
                    follow_redirects=False,
                ) as response:
                    self._progress(
                        "http_response_headers",
                        url=url,
                        status_code=response.status_code,
                        content_length=response.headers.get("content-length"),
                        accept_ranges=response.headers.get("accept-ranges"),
                        etag=response.headers.get("etag"),
                    )
                    length = response.headers.get("content-length")
                    if length and int(length) > limit:
                        raise FetchFailure("content_too_large", f"content length exceeds {limit} bytes")
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > limit:
                            raise FetchFailure("content_too_large", f"stream exceeds {limit} bytes")
                        chunks.append(chunk)
                        self._progress(
                            "http_body_progress",
                            url=url,
                            byte_count=total,
                            chunk_size=len(chunk),
                        )
            self._progress("http_request_completed", url=url, byte_count=total)
            return response, b"".join(chunks)
        except asyncio.CancelledError:
            self._progress(
                "http_request_cancelled",
                url=url,
                byte_count=total,
                partial_body=b"".join(chunks),
                status_code=response.status_code if response is not None else None,
                accept_ranges=(response.headers.get("accept-ranges") if response is not None else None),
                etag=(response.headers.get("etag") if response is not None else None),
            )
            raise
        except TimeoutError as error:
            self._progress(
                "http_request_hard_timeout",
                url=url,
                byte_count=total,
                partial_body=b"".join(chunks),
                status_code=response.status_code if response is not None else None,
                accept_ranges=(response.headers.get("accept-ranges") if response is not None else None),
                etag=(response.headers.get("etag") if response is not None else None),
            )
            raise httpx.ReadTimeout(
                f"request exceeded bounded total time of {self.max_request_seconds:g} seconds"
            ) from error

    async def _request_bytes_with_retries(
        self,
        url: str,
        limit: int,
        *,
        request_headers: dict[str, str] | None = None,
    ) -> tuple[httpx.Response, bytes]:
        last_error: httpx.TransportError | None = None
        for attempt in range(self.max_transient_retries + 1):
            profile = "identity" if attempt == 0 else "curl_compatible_identity"
            user_agent = USER_AGENT if attempt == 0 else COMPATIBILITY_USER_AGENT
            try:
                response, body = await self._request_bytes(
                    url,
                    limit,
                    user_agent=user_agent,
                    request_headers=request_headers,
                )
            except httpx.TransportError as error:
                self.request_trace.append(
                    {
                        "url": url,
                        "attempt": attempt + 1,
                        "user_agent_profile": profile,
                        "result": "transport_error",
                        "error_type": type(error).__name__,
                    }
                )
                last_error = error
                if attempt >= self.max_transient_retries:
                    raise
            else:
                self.request_trace.append(
                    {
                        "url": url,
                        "attempt": attempt + 1,
                        "user_agent_profile": profile,
                        "result": "response",
                        "status_code": response.status_code,
                    }
                )
                if response.status_code != 429 and response.status_code < 500:
                    return response, body
                if attempt >= self.max_transient_retries:
                    return response, body
            await asyncio.sleep(0.1 * (attempt + 1))
        assert last_error is not None
        raise last_error

    async def check_robots(self, url: str) -> RobotsCheck:
        parts = urlsplit(url)
        origin = urlunsplit((parts.scheme, parts.netloc, "/robots.txt", "", ""))
        cache_key = f"{parts.scheme.lower()}://{parts.netloc.lower()}"
        if cache_key in self._robots:
            record = self._robots[cache_key]
            if record.body and record.status_code is not None and 200 <= record.status_code < 300:
                decision = "allow" if robots_can_fetch(record.body, USER_AGENT, url) else "deny"
                return RobotsCheck(record.robots_url, decision, record.status_code, record.body)
            return record
        try:
            response, body = await self._request_bytes_with_retries(origin, 1_000_000)
        except (FetchFailure, httpx.TransportError) as error:
            diagnostic = f"{type(error).__name__}: {error}"
            record = RobotsCheck(origin, "deny_unavailable", None, diagnostic.encode("utf-8"))
            self._robots[cache_key] = record
            return record
        if response.status_code in {401, 403} or response.status_code >= 500:
            decision = "deny_http_status"
        elif 200 <= response.status_code < 300:
            decision = "allow" if robots_can_fetch(body, USER_AGENT, url) else "deny"
        else:
            decision = "allow_missing"
        record = RobotsCheck(origin, decision, response.status_code, body)
        self._robots[cache_key] = record
        return record

    async def fetch(
        self, url: str, *, request_headers: dict[str, str] | None = None
    ) -> FetchedPage:
        requested = normalize_url(url)
        robots = await self.check_robots(requested)
        if not robots.decision.startswith("allow"):
            diagnostic = robots.body.decode("utf-8", errors="replace").strip()[:500]
            suffix = f": {diagnostic}" if diagnostic else ""
            raise FetchFailure("robots_denied", f"robots decision: {robots.decision}{suffix}")

        current = requested
        redirects: list[str] = []
        for _ in range(self.max_redirects + 1):
            current_headers = (
                request_headers
                if (urlsplit(current).hostname or "").casefold()
                == (urlsplit(requested).hostname or "").casefold()
                else None
            )
            response, body = await self._request_bytes_with_retries(
                current, self.max_bytes, request_headers=current_headers
            )
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location")
                if not location:
                    raise FetchFailure("redirect_without_location", "redirect response has no Location header")
                target = normalize_url(urljoin(current, location))
                await self._validate(target)
                target_robots = await self.check_robots(target)
                if not target_robots.decision.startswith("allow"):
                    raise FetchFailure("robots_denied", f"redirect target robots decision: {target_robots.decision}")
                robots = target_robots
                redirects.append(target)
                current = target
                continue
            if response.status_code >= 400:
                raise FetchFailure("http_error", f"HTTP {response.status_code}", status_code=response.status_code)
            content_type = response.headers.get("content-type", "application/octet-stream").split(";", 1)[0].lower()
            return FetchedPage(
                requested_url=requested,
                final_url=normalize_url(str(response.url)),
                redirect_chain=tuple(redirects),
                status_code=response.status_code,
                content_type=content_type,
                body=body,
                sha256=hashlib.sha256(body).hexdigest(),
                robots=robots,
            )
        raise FetchFailure("too_many_redirects", f"more than {self.max_redirects} redirects")
