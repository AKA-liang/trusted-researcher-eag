"""Bounded, robots-aware HTTP fetcher for allowlisted public web pages."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import httpx

from .security import URLSecurityError, resolve_and_validate_url
from .urls import normalize_url


USER_AGENT = "TrustedResearcherBot/0.1"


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
    ) -> None:
        self.client = client
        self.allowed_domains = {domain.lower().rstrip(".") for domain in allowed_domains}
        self.max_bytes = max_bytes
        self.max_redirects = max_redirects
        self.max_transient_retries = max_transient_retries
        self._robots: dict[str, RobotsCheck] = {}

    async def _validate(self, url: str) -> None:
        host = urlsplit(url).hostname or ""
        if not domain_is_allowed(host, self.allowed_domains):
            raise FetchFailure("domain_not_allowed", f"domain is outside task allowlist: {host}")
        try:
            await resolve_and_validate_url(url)
        except URLSecurityError as error:
            raise FetchFailure("url_security", str(error)) from error

    async def _request_bytes(self, url: str, limit: int) -> tuple[httpx.Response, bytes]:
        await self._validate(url)
        async with self.client.stream(
            "GET",
            url,
            headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.1"},
            follow_redirects=False,
        ) as response:
            length = response.headers.get("content-length")
            if length and int(length) > limit:
                raise FetchFailure("content_too_large", f"content length exceeds {limit} bytes")
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > limit:
                    raise FetchFailure("content_too_large", f"stream exceeds {limit} bytes")
                chunks.append(chunk)
        return response, b"".join(chunks)

    async def check_robots(self, url: str) -> RobotsCheck:
        parts = urlsplit(url)
        origin = urlunsplit((parts.scheme, parts.netloc, "/robots.txt", "", ""))
        cache_key = f"{parts.scheme.lower()}://{parts.netloc.lower()}"
        if cache_key in self._robots:
            record = self._robots[cache_key]
            if record.decision.startswith("allow") and record.body:
                parser = RobotFileParser()
                parser.set_url(record.robots_url)
                parser.parse(record.body.decode("utf-8", errors="replace").splitlines())
                decision = "allow" if parser.can_fetch(USER_AGENT, url) else "deny"
                return RobotsCheck(record.robots_url, decision, record.status_code, record.body)
            return record
        response = None
        body = b""
        last_error: Exception | None = None
        for attempt in range(self.max_transient_retries + 1):
            try:
                response, body = await self._request_bytes(origin, 1_000_000)
                break
            except httpx.TransportError as error:
                last_error = error
                if attempt < self.max_transient_retries:
                    await asyncio.sleep(0.1 * (attempt + 1))
            except FetchFailure as error:
                last_error = error
                break
        if response is None:
            record = RobotsCheck(origin, "deny_unavailable", None, str(last_error).encode("utf-8"))
            self._robots[cache_key] = record
            return record
        if response.status_code in {401, 403} or response.status_code >= 500:
            decision = "deny_http_status"
        elif 200 <= response.status_code < 300:
            parser = RobotFileParser()
            parser.set_url(origin)
            parser.parse(body.decode("utf-8", errors="replace").splitlines())
            decision = "allow" if parser.can_fetch(USER_AGENT, url) else "deny"
        else:
            decision = "allow_missing"
        record = RobotsCheck(origin, decision, response.status_code, body)
        self._robots[cache_key] = record
        return record

    async def fetch(self, url: str) -> FetchedPage:
        requested = normalize_url(url)
        robots = await self.check_robots(requested)
        if not robots.decision.startswith("allow"):
            raise FetchFailure("robots_denied", f"robots decision: {robots.decision}")

        current = requested
        redirects: list[str] = []
        for _ in range(self.max_redirects + 1):
            response, body = await self._request_bytes(current, self.max_bytes)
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
