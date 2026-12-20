"""Restricted browser transport for BSE's public WAF-protected search APIs.

BSE currently distinguishes the user's normal browser/VPN path from a client
whose HTTPS connection is pinned directly to a validated public edge address.
This transport is deliberately narrow: it only accepts BSE read-only request
specifications, validates every target through the normal public-IP resolver,
allows browser traffic only to the configured official domain, and never
persists challenge cookies.  The browser may use the host operating system's
explicit proxy/VPN path, but it cannot navigate to arbitrary hosts.
"""

from __future__ import annotations

import base64
import hashlib
import json
from importlib.metadata import PackageNotFoundError, version
from typing import Any
from urllib.parse import urlencode, urlsplit

from .browser_fetcher import BrowserPage, default_browser_channel
from .http_fetcher import FetchFailure, SafeHTTPFetcher, domain_is_allowed
from .mainland_exchange_connectors import ExchangeRequest
from .security import (
    HostResolver,
    URLGuardPolicy,
    URLSecurityError,
    resolve_and_validate_host,
    validate_url_syntax,
)
from .urls import normalize_url


def _playwright_version() -> str:
    try:
        return version("playwright")
    except PackageNotFoundError:
        return "unavailable"


class BSETrustedBrowserTransport:
    """Execute BSE's same-origin public search POST through a restricted browser."""

    def __init__(
        self,
        *,
        robots_fetcher: SafeHTTPFetcher,
        allowed_domains: set[str] | None = None,
        resolver: HostResolver = resolve_and_validate_host,
        browser_channel: str | None = None,
        browser_executable: str | None = None,
        timeout_ms: int = 30_000,
        max_bytes: int = 20_000_000,
    ) -> None:
        self.allowed_domains = {
            item.casefold().rstrip(".")
            for item in (allowed_domains or {"bse.cn"})
        }
        if self.allowed_domains != {"bse.cn"}:
            raise ValueError("BSE trusted browser transport is restricted to bse.cn")
        self.robots_fetcher = robots_fetcher
        self.resolver = resolver
        self.browser_channel = browser_channel or default_browser_channel(
            browser_executable
        )
        self.browser_executable = browser_executable
        self.timeout_ms = timeout_ms
        self.max_bytes = max_bytes
        self.fetcher_version = _playwright_version()

    async def _preflight(self, url: str) -> tuple[str, tuple[str, ...], Any]:
        normalized = normalize_url(url)
        host = (urlsplit(normalized).hostname or "").casefold().rstrip(".")
        if not domain_is_allowed(host, self.allowed_domains):
            raise FetchFailure(
                "domain_not_allowed",
                f"BSE browser target is outside the official allowlist: {host}",
            )
        try:
            validated_host, port = validate_url_syntax(normalized)
            addresses = await self.resolver(
                validated_host,
                port,
                URLGuardPolicy(),
            )
        except URLSecurityError as error:
            raise FetchFailure("url_security", str(error)) from error
        robots = await self.robots_fetcher.check_robots(normalized)
        if not robots.decision.startswith("allow"):
            raise FetchFailure(
                "robots_denied",
                f"BSE browser robots decision: {robots.decision}",
            )
        return normalized, addresses, robots

    async def execute(self, request: ExchangeRequest) -> BrowserPage:
        if request.method not in {"GET", "POST"}:
            raise ValueError("BSE trusted browser transport supports GET and POST")
        if request.method == "POST" and not request.bootstrap_url:
            raise ValueError("BSE browser request requires an official bootstrap URL")
        requested, request_addresses, robots = await self._preflight(request.url)
        if request.bootstrap_url:
            bootstrap, bootstrap_addresses, _ = await self._preflight(
                request.bootstrap_url
            )
        else:
            requested_parts = urlsplit(requested)
            bootstrap, bootstrap_addresses, _ = await self._preflight(
                f"{requested_parts.scheme}://{requested_parts.netloc}/"
            )
        headers = {
            key: value
            for key, value in request.headers
            if key.casefold()
            in {
                "accept",
                "content-type",
                "referer",
                "x-requested-with",
            }
        }
        if request.json_body is not None:
            body_text = json.dumps(
                request.json_body,
                ensure_ascii=False,
                separators=(",", ":"),
            )
        else:
            body_text = urlencode(request.form)
        if len(body_text.encode("utf-8")) > 1_000_000:
            raise FetchFailure(
                "request_body_too_large",
                "BSE read-only search request exceeds 1000000 bytes",
            )
        try:
            from playwright.async_api import Error as PlaywrightError
            from playwright.async_api import TimeoutError as PlaywrightTimeoutError
            from playwright.async_api import async_playwright
        except ImportError as error:
            raise FetchFailure(
                "browser_dependency_unavailable",
                "Playwright is not installed",
            ) from error

        browser = None
        context = None
        page = None
        blocked_requests = 0
        allowed_requests = 0
        try:
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(
                    headless=True,
                    channel=self.browser_channel,
                    executable_path=self.browser_executable,
                    args=[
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
                    viewport={"width": 1280, "height": 900},
                )
                page = await context.new_page()

                async def route_request(route) -> None:
                    nonlocal blocked_requests, allowed_requests
                    target = route.request.url
                    parts = urlsplit(target)
                    if parts.scheme in {"data", "blob", "about"}:
                        allowed_requests += 1
                        await route.continue_()
                        return
                    host = (parts.hostname or "").casefold().rstrip(".")
                    if not domain_is_allowed(host, self.allowed_domains):
                        blocked_requests += 1
                        await route.abort("blockedbyclient")
                        return
                    try:
                        validated_host, port = validate_url_syntax(target)
                        await self.resolver(
                            validated_host,
                            port,
                            URLGuardPolicy(),
                        )
                    except (URLSecurityError, ValueError):
                        blocked_requests += 1
                        await route.abort("blockedbyclient")
                        return
                    if route.request.is_navigation_request():
                        navigation_robots = (
                            await self.robots_fetcher.check_robots(target)
                        )
                        if not navigation_robots.decision.startswith("allow"):
                            blocked_requests += 1
                            await route.abort("blockedbyclient")
                            return
                    if route.request.resource_type in {
                        "image",
                        "media",
                        "font",
                        "websocket",
                    }:
                        blocked_requests += 1
                        await route.abort("blockedbyclient")
                        return
                    allowed_requests += 1
                    await route.continue_()

                await page.route("**/*", route_request)
                if request.method == "GET":
                    response = await page.goto(
                        bootstrap,
                        wait_until="domcontentloaded",
                        timeout=self.timeout_ms,
                    )
                    if response is None:
                        raise FetchFailure(
                            "browser_no_response",
                            "BSE document bootstrap returned no response",
                        )
                    evaluated = await page.evaluate(
                        """async ({url, headers, maxBytes}) => {
                            const response = await fetch(url, {
                                method: "GET",
                                headers,
                                credentials: "include",
                                cache: "no-store",
                                redirect: "follow"
                            });
                            const buffer = await response.arrayBuffer();
                            if (buffer.byteLength > maxBytes) {
                                return {
                                    status: 0,
                                    error: "content_too_large",
                                    byteLength: buffer.byteLength
                                };
                            }
                            const bytes = new Uint8Array(buffer);
                            let binary = "";
                            const chunk = 0x8000;
                            for (let offset = 0; offset < bytes.length; offset += chunk) {
                                binary += String.fromCharCode(
                                    ...bytes.subarray(offset, offset + chunk)
                                );
                            }
                            return {
                                status: response.status,
                                url: response.url,
                                contentType: response.headers.get("content-type") || "",
                                bodyBase64: btoa(binary)
                            };
                        }""",
                        {
                            "url": requested,
                            "headers": headers,
                            "maxBytes": self.max_bytes,
                        },
                    )
                    if evaluated.get("error") == "content_too_large":
                        raise FetchFailure(
                            "content_too_large",
                            (
                                "BSE browser response exceeds "
                                f"{self.max_bytes} bytes"
                            ),
                        )
                    result = evaluated
                    try:
                        result_body = base64.b64decode(
                            str(evaluated["bodyBase64"]),
                            validate=True,
                        )
                    except (KeyError, ValueError) as error:
                        raise FetchFailure(
                            "browser_invalid_response_body",
                            "BSE browser returned invalid base64 response bytes",
                        ) from error
                else:
                    response = await page.goto(
                        bootstrap,
                        wait_until="domcontentloaded",
                        timeout=self.timeout_ms,
                    )
                    if response is None:
                        raise FetchFailure(
                            "browser_no_response",
                            "BSE bootstrap navigation returned no response",
                        )
                    evaluated = await page.evaluate(
                        """async ({url, headers, body}) => {
                            const response = await fetch(url, {
                                method: "POST",
                                headers,
                                body,
                                credentials: "include",
                                cache: "no-store",
                                redirect: "follow"
                            });
                            return {
                                status: response.status,
                                url: response.url,
                                contentType: response.headers.get("content-type") || "",
                                text: await response.text()
                            };
                        }""",
                        {
                            "url": requested,
                            "headers": headers,
                            "body": body_text,
                        },
                    )
                    result = evaluated
                    result_body = str(evaluated["text"]).encode("utf-8")
                status_code = int(result["status"])
                final_url = normalize_url(str(result["url"] or requested))
                final_host = (
                    urlsplit(final_url).hostname or ""
                ).casefold().rstrip(".")
                if not domain_is_allowed(final_host, self.allowed_domains):
                    raise FetchFailure(
                        "browser_redirect_not_allowed",
                        "BSE API redirected outside the official allowlist",
                    )
                await self._preflight(final_url)
                body = result_body
                if len(body) > self.max_bytes:
                    raise FetchFailure(
                        "content_too_large",
                        f"BSE browser response exceeds {self.max_bytes} bytes",
                    )
                if status_code >= 400:
                    raise FetchFailure(
                        "http_error",
                        f"BSE browser API HTTP {status_code}",
                        status_code=status_code,
                    )
                content_type = (
                    str(result["contentType"])
                    .split(";", 1)[0]
                    .strip()
                    .casefold()
                    or "application/json"
                )
                return BrowserPage(
                    requested_url=requested,
                    final_url=final_url,
                    redirect_chain=(),
                    status_code=status_code,
                    content_type=content_type,
                    body=body,
                    sha256=hashlib.sha256(body).hexdigest(),
                    robots=robots,
                    response_header_subset={
                        "content-type": str(result["contentType"])
                    },
                    metadata={
                        "engine": "playwright",
                        "engine_version": self.fetcher_version,
                        "browser_channel": self.browser_channel
                        or "bundled-chromium",
                        "network_mode": (
                            "system_proxy_or_vpn_after_independent_public_ip_validation"
                        ),
                        "validated_request_addresses": list(request_addresses),
                        "validated_bootstrap_addresses": list(
                            bootstrap_addresses
                        ),
                        "allowed_domains": sorted(self.allowed_domains),
                        "allowed_request_count": allowed_requests,
                        "blocked_request_count": blocked_requests,
                        "challenge_cookie_values_persisted": False,
                    },
                )
        except FetchFailure:
            raise
        except PlaywrightTimeoutError as error:
            raise FetchFailure(
                "browser_timeout",
                f"BSE browser exceeded {self.timeout_ms} ms",
            ) from error
        except PlaywrightError as error:
            raise FetchFailure(
                "browser_error",
                f"{type(error).__name__}: {error}",
            ) from error
        finally:
            if page is not None:
                try:
                    await page.unroute_all(behavior="ignoreErrors")
                except Exception:
                    pass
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
