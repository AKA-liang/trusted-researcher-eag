"""Local, bounded Playwright fetcher for JavaScript-rendered evidence pages."""

from __future__ import annotations

import base64
import hashlib
import os
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
from typing import Any
from urllib.parse import urlsplit

from .http_fetcher import FetchFailure, RobotsCheck, SafeHTTPFetcher, USER_AGENT, domain_is_allowed
from .security import URLSecurityError, resolve_and_validate_host, resolve_and_validate_url
from .urls import normalize_url


@dataclass(frozen=True, slots=True)
class BrowserPage:
    requested_url: str
    final_url: str
    redirect_chain: tuple[str, ...]
    status_code: int
    content_type: str
    body: bytes
    sha256: str
    robots: RobotsCheck
    response_header_subset: dict[str, str]
    screenshot: bytes | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


def _playwright_version() -> str:
    try:
        return version("playwright")
    except PackageNotFoundError:
        return "unavailable"


def host_resolver_rules(pins: dict[str, str]) -> str:
    return ", ".join(f"MAP {host} {address}" for host, address in sorted(pins.items()))


class SafeBrowserFetcher:
    """Render a single public page without sessions, credentials, or downloads.

    The main document hostname is mapped to an address approved immediately
    before Chromium starts. Requests to other network hosts are aborted. This
    intentionally trades some site compatibility for a narrow SSRF boundary.
    """

    def __init__(
        self,
        *,
        allowed_domains: set[str],
        robots_fetcher: SafeHTTPFetcher,
        max_bytes: int = 8_000_000,
        timeout_ms: int = 30_000,
        settle_ms: int = 750,
        capture_screenshot: bool = False,
        browser_channel: str | None = None,
        browser_executable: str | None = None,
    ) -> None:
        self.allowed_domains = {domain.lower().rstrip(".") for domain in allowed_domains}
        self.robots_fetcher = robots_fetcher
        self.max_bytes = max_bytes
        self.timeout_ms = timeout_ms
        self.settle_ms = settle_ms
        self.capture_screenshot = capture_screenshot
        self.browser_channel = browser_channel
        self.browser_executable = browser_executable or os.environ.get("TR_BROWSER_EXECUTABLE")
        self.fetcher_version = _playwright_version()

    async def _preflight(self, url: str) -> tuple[str, str, tuple[str, ...], RobotsCheck]:
        requested = normalize_url(url)
        host = urlsplit(requested).hostname or ""
        if not domain_is_allowed(host, self.allowed_domains):
            raise FetchFailure("domain_not_allowed", f"domain is outside task allowlist: {host}")
        try:
            _, _, addresses = await resolve_and_validate_url(requested)
        except URLSecurityError as error:
            raise FetchFailure("url_security", str(error)) from error
        robots = await self.robots_fetcher.check_robots(requested)
        if not robots.decision.startswith("allow"):
            raise FetchFailure("robots_denied", f"robots decision: {robots.decision}")
        return requested, host, addresses, robots

    async def fetch(self, url: str) -> BrowserPage:
        requested, requested_host, addresses, robots = await self._preflight(url)
        pinned_hosts = {requested_host: addresses[0]}
        for allowed_domain in sorted(self.allowed_domains):
            if allowed_domain not in pinned_hosts:
                allowed_addresses = await resolve_and_validate_host(allowed_domain, 443)
                pinned_hosts[allowed_domain] = allowed_addresses[0]
        try:
            from playwright.async_api import Error as PlaywrightError
            from playwright.async_api import TimeoutError as PlaywrightTimeoutError
            from playwright.async_api import async_playwright
        except ImportError as error:
            raise FetchFailure("browser_dependency_unavailable", "Playwright is not installed") from error

        browser = None
        context = None
        blocked_requests = 0
        allowed_requests = 0
        redirect_chain: list[str] = []
        response_headers: dict[str, str] = {}
        status_code = 0
        try:
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(
                    headless=True,
                    channel=self.browser_channel,
                    executable_path=self.browser_executable,
                    args=[
                        f"--host-resolver-rules={host_resolver_rules(pinned_hosts)}",
                        "--disable-background-networking",
                        "--disable-component-update",
                        "--disable-default-apps",
                        "--disable-extensions",
                        "--disable-sync",
                        "--metrics-recording-only",
                        "--no-first-run",
                    ],
                )
                context = await browser.new_context(
                    accept_downloads=False,
                    bypass_csp=False,
                    java_script_enabled=True,
                    service_workers="block",
                    user_agent=USER_AGENT,
                    viewport={"width": 1440, "height": 1000},
                )
                page = await context.new_page()

                async def route_request(route) -> None:
                    nonlocal allowed_requests, blocked_requests
                    request_url = route.request.url
                    parts = urlsplit(request_url)
                    if parts.scheme in {"data", "blob", "about"}:
                        allowed_requests += 1
                        await route.continue_()
                        return
                    request_host = (parts.hostname or "").lower().rstrip(".")
                    if request_host not in pinned_hosts:
                        blocked_requests += 1
                        await route.abort("blockedbyclient")
                        return
                    try:
                        await resolve_and_validate_url(request_url)
                    except (URLSecurityError, ValueError):
                        blocked_requests += 1
                        await route.abort("blockedbyclient")
                        return
                    if route.request.is_navigation_request():
                        navigation_robots = await self.robots_fetcher.check_robots(request_url)
                        if not navigation_robots.decision.startswith("allow"):
                            blocked_requests += 1
                            await route.abort("blockedbyclient")
                            return
                    if route.request.resource_type in {"image", "media", "font", "websocket"}:
                        blocked_requests += 1
                        await route.abort("blockedbyclient")
                        return
                    allowed_requests += 1
                    await route.continue_()

                await page.route("**/*", route_request)

                def record_response(response) -> None:
                    if response.request.is_navigation_request():
                        normalized = normalize_url(response.url)
                        if not redirect_chain or redirect_chain[-1] != normalized:
                            redirect_chain.append(normalized)

                page.on("response", record_response)
                response = await page.goto(requested, wait_until="domcontentloaded", timeout=self.timeout_ms)
                if response is None:
                    raise FetchFailure("browser_no_response", "browser navigation returned no response")
                status_code = response.status
                response_headers = await response.all_headers()
                try:
                    await page.wait_for_load_state("networkidle", timeout=min(5_000, self.timeout_ms))
                except PlaywrightTimeoutError:
                    pass
                if self.settle_ms:
                    await page.wait_for_timeout(self.settle_ms)
                final_url = normalize_url(page.url)
                final_host = urlsplit(final_url).hostname or ""
                if final_host not in pinned_hosts or not domain_is_allowed(final_host, self.allowed_domains):
                    raise FetchFailure("browser_redirect_not_allowed", "browser navigated outside the pinned task host")
                await resolve_and_validate_url(final_url)
                final_robots = await self.robots_fetcher.check_robots(final_url)
                if not final_robots.decision.startswith("allow"):
                    raise FetchFailure("robots_denied", f"final URL robots decision: {final_robots.decision}")
                html = await page.content()
                body = html.encode("utf-8")
                if len(body) > self.max_bytes:
                    raise FetchFailure("content_too_large", f"rendered DOM exceeds {self.max_bytes} bytes")
                screenshot = await page.screenshot(full_page=False) if self.capture_screenshot else None
                if status_code >= 400:
                    raise FetchFailure("http_error", f"browser HTTP {status_code}", status_code=status_code)
                return BrowserPage(
                    requested_url=requested,
                    final_url=final_url,
                    redirect_chain=tuple(redirect_chain[:-1]),
                    status_code=status_code,
                    content_type=response_headers.get("content-type", "text/html").split(";", 1)[0].lower(),
                    body=body,
                    sha256=hashlib.sha256(body).hexdigest(),
                    robots=final_robots,
                    response_header_subset={
                        key: value
                        for key, value in response_headers.items()
                        if key.lower() in {"content-type", "content-language", "etag", "last-modified", "cache-control"}
                    },
                    screenshot=screenshot,
                    metadata={
                        "engine": "playwright",
                        "engine_version": self.fetcher_version,
                        "browser_channel": self.browser_channel or "bundled-chromium",
                        "browser_executable": self.browser_executable,
                        "requested_host": requested_host,
                        "pinned_hosts": pinned_hosts,
                        "allowed_request_count": allowed_requests,
                        "blocked_request_count": blocked_requests,
                    },
                )
        except FetchFailure:
            raise
        except PlaywrightTimeoutError as error:
            raise FetchFailure("browser_timeout", f"browser exceeded {self.timeout_ms} ms") from error
        except PlaywrightError as error:
            raise FetchFailure("browser_error", type(error).__name__) from error
        finally:
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            if browser is not None:
                try:
                    await browser.close()
                except Exception:
                    pass


def decode_crawl4ai_screenshot(value: str | None) -> bytes | None:
    """Compatibility helper for a future Crawl4AI adapter."""

    if not value:
        return None
    return base64.b64decode(value, validate=True)
