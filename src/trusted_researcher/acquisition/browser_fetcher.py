"""Local, bounded Playwright fetcher for JavaScript-rendered evidence pages."""

from __future__ import annotations

import base64
import hashlib
import os
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

from .http_fetcher import FetchFailure, RobotsCheck, SafeHTTPFetcher, USER_AGENT, domain_is_allowed
from .interaction_discovery import discover_interactions, interaction_discovery_payload
from .security import (
    HostResolver,
    URLGuardPolicy,
    URLSecurityError,
    resolve_and_validate_host,
    validate_url_syntax,
)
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


def default_browser_channel(browser_executable: str | None = None) -> str | None:
    """Use an installed Chrome on Windows when Playwright's bundled browser is absent."""

    configured = os.environ.get("TR_BROWSER_CHANNEL")
    if configured:
        return configured
    if browser_executable or os.name != "nt":
        return None
    chrome = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe"
    return "chrome" if chrome.is_file() else None


def host_resolver_rules(pins: dict[str, str]) -> str:
    def literal(address: str) -> str:
        return f"[{address}]" if ":" in address and not address.startswith("[") else address

    return ", ".join(f"MAP {host} {literal(address)}" for host, address in sorted(pins.items()))


def browser_pin_candidates(addresses: tuple[str, ...]) -> tuple[str, ...]:
    """Prefer IPv4 pins when available because Chrome cannot fail over a fixed IPv6 MAP rule."""

    ipv4 = tuple(address for address in addresses if ":" not in address)
    return ipv4 or addresses


def normalize_browser_final_url(value: str) -> str:
    """Classify Chromium internal/error pages as acquisition failures."""

    try:
        return normalize_url(value)
    except (TypeError, ValueError) as error:
        scheme = urlsplit(value).scheme.casefold() if isinstance(value, str) else ""
        raise FetchFailure(
            "browser_invalid_final_url",
            f"browser ended on a non-HTTP(S) page ({scheme or 'missing-scheme'})",
        ) from error


async def add_optional_domain_pins(
    pinned_hosts: dict[str, str],
    allowed_domains: set[str],
    *,
    resolver: HostResolver | None = None,
) -> dict[str, str]:
    """Pin resolvable allowlist roots without making them fetch prerequisites.

    A task commonly allows a registrable root such as ``samr.gov.cn`` while
    the actual page lives at ``std.samr.gov.cn``. The root may intentionally
    have no DNS record. The requested host remains mandatory and is pinned by
    preflight; these extra roots only support legitimate same-site redirects.
    """

    skipped: dict[str, str] = {}
    for allowed_domain in sorted(allowed_domains):
        if allowed_domain in pinned_hosts:
            continue
        try:
            allowed_addresses = (
                await resolver(allowed_domain, 443, URLGuardPolicy())
                if resolver is not None
                else await resolve_and_validate_host(allowed_domain, 443)
            )
        except URLSecurityError as error:
            skipped[allowed_domain] = str(error)
            continue
        pinned_hosts[allowed_domain] = allowed_addresses[0]
    return skipped


async def wait_for_dom_stability(
    page,
    *,
    minimum_wait_ms: int,
    maximum_wait_ms: int = 6_000,
    poll_ms: int = 250,
    stable_polls: int = 3,
) -> dict[str, int | bool]:
    """Wait for visible body text to stop changing after a minimum settle time."""

    minimum_wait_ms = max(0, min(minimum_wait_ms, maximum_wait_ms))
    if minimum_wait_ms:
        await page.wait_for_timeout(minimum_wait_ms)
    elapsed_ms = minimum_wait_ms
    previous_signature: str | None = None
    consecutive_stable = 0
    samples = 0
    visible_text_chars = 0
    while elapsed_ms <= maximum_wait_ms:
        visible_text = await page.evaluate("document.body ? document.body.innerText : ''")
        visible_text_chars = len(visible_text or "")
        signature = hashlib.sha256((visible_text or "").encode("utf-8")).hexdigest()
        samples += 1
        if signature == previous_signature:
            consecutive_stable += 1
        else:
            previous_signature = signature
            consecutive_stable = 0
        if consecutive_stable >= stable_polls:
            return {
                "stabilized": True,
                "elapsed_ms": elapsed_ms,
                "samples": samples,
                "visible_text_chars": visible_text_chars,
            }
        if elapsed_ms + poll_ms > maximum_wait_ms:
            break
        await page.wait_for_timeout(poll_ms)
        elapsed_ms += poll_ms
    return {
        "stabilized": False,
        "elapsed_ms": elapsed_ms,
        "samples": samples,
        "visible_text_chars": visible_text_chars,
    }


async def execute_interaction_steps(
    page: Any,
    steps: tuple[dict[str, Any], ...],
    *,
    allowed_domains: set[str],
    robots_fetcher: SafeHTTPFetcher,
    timeout_ms: int,
) -> list[dict[str, Any]]:
    """Execute only explicitly authorized, bounded steps and never log filled values."""

    log: list[dict[str, Any]] = []
    for index, step in enumerate(steps, start=1):
        action = str(step.get("action", ""))
        selector = step.get("selector")
        milliseconds = min(max(int(step.get("milliseconds", 0)), 0), 10_000)
        row: dict[str, Any] = {"sequence": index, "action": action, "selector": selector}
        try:
            if action == "wait_for":
                await page.locator(selector).first.wait_for(state="visible", timeout=timeout_ms)
            elif action == "scroll":
                await page.evaluate("window.scrollBy(0, Math.max(window.innerHeight, 800))")
            elif action == "fill_from_env":
                environment_variable = str(step.get("environment_variable", ""))
                value = os.environ.get(environment_variable)
                if value is None:
                    raise FetchFailure(
                        "browser_interaction_secret_unavailable",
                        f"configured environment variable is unavailable: {environment_variable}",
                    )
                await page.locator(selector).first.fill(value, timeout=timeout_ms)
                row["value_source"] = "environment_variable"
                row["value_persisted"] = False
            elif action == "click":
                locator = page.locator(selector).first
                href = await locator.get_attribute("href")
                if href:
                    target = normalize_url(urljoin(page.url, href))
                    host = (urlsplit(target).hostname or "").casefold().rstrip(".")
                    if not domain_is_allowed(host, allowed_domains):
                        raise FetchFailure(
                            "browser_interaction_domain_not_allowed",
                            f"interactive click target is outside task allowlist: {host}",
                        )
                    robots = await robots_fetcher.check_robots(target)
                    if not robots.decision.startswith("allow"):
                        raise FetchFailure(
                            "robots_denied", f"interactive click robots decision: {robots.decision}"
                        )
                    await locator.evaluate("element => element.removeAttribute('target')")
                    row["validated_navigation_target"] = target
                await locator.click(timeout=timeout_ms)
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=min(timeout_ms, 10_000))
                except Exception:
                    pass
            else:
                raise FetchFailure(
                    "browser_interaction_invalid", f"unsupported interaction action: {action}"
                )
            if milliseconds:
                await page.wait_for_timeout(milliseconds)
            row["status"] = "succeeded"
            log.append(row)
        except FetchFailure:
            raise
        except Exception as error:
            raise FetchFailure(
                "browser_interaction_failed",
                f"interaction step {index} ({action}) failed: {type(error).__name__}",
            ) from error
    return log


class SafeBrowserFetcher:
    """Render a guarded page, optionally with an explicitly authorized local session.

    The main document hostname is mapped to an address approved immediately
    before Chromium starts. Requests to other network hosts are aborted. This
    intentionally trades some site compatibility for a narrow SSRF boundary.
    Interaction values can be sourced from environment variables and are never
    included in the action log. Downloads remain disabled.
    """

    def __init__(
        self,
        *,
        allowed_domains: set[str],
        robots_fetcher: SafeHTTPFetcher,
        max_bytes: int = 8_000_000,
        timeout_ms: int = 30_000,
        settle_ms: int = 2_500,
        capture_screenshot: bool = False,
        browser_channel: str | None = None,
        browser_executable: str | None = None,
        resolver: HostResolver = resolve_and_validate_host,
        interaction_steps: tuple[dict[str, Any], ...] = (),
        storage_state_path: str | None = None,
    ) -> None:
        self.allowed_domains = {domain.lower().rstrip(".") for domain in allowed_domains}
        self.robots_fetcher = robots_fetcher
        self.max_bytes = max_bytes
        self.timeout_ms = timeout_ms
        self.settle_ms = settle_ms
        self.capture_screenshot = capture_screenshot
        self.browser_executable = browser_executable or os.environ.get("TR_BROWSER_EXECUTABLE")
        self.browser_channel = browser_channel or default_browser_channel(self.browser_executable)
        self.resolver = resolver
        self.interaction_steps = interaction_steps
        self.storage_state_path = storage_state_path
        self._next_pin_by_host: dict[str, int] = {}
        self.fetcher_version = _playwright_version()

    async def _preflight(self, url: str) -> tuple[str, str, tuple[str, ...], RobotsCheck]:
        requested = normalize_url(url)
        host = urlsplit(requested).hostname or ""
        if not domain_is_allowed(host, self.allowed_domains):
            raise FetchFailure("domain_not_allowed", f"domain is outside task allowlist: {host}")
        try:
            validated_host, port = validate_url_syntax(requested)
            addresses = await self.resolver(validated_host, port, URLGuardPolicy())
        except URLSecurityError as error:
            raise FetchFailure("url_security", str(error)) from error
        robots = await self.robots_fetcher.check_robots(requested)
        if not robots.decision.startswith("allow"):
            raise FetchFailure("robots_denied", f"robots decision: {robots.decision}")
        return requested, host, addresses, robots

    async def fetch(self, url: str) -> BrowserPage:
        if self.storage_state_path and not Path(self.storage_state_path).is_file():
            raise FetchFailure(
                "browser_storage_state_unavailable",
                f"browser storage state file does not exist: {self.storage_state_path}",
            )
        requested, requested_host, addresses, robots = await self._preflight(url)
        pin_candidates = browser_pin_candidates(addresses)
        pin_index = self._next_pin_by_host.get(requested_host, 0) % len(pin_candidates)
        self._next_pin_by_host[requested_host] = pin_index + 1
        pinned_hosts = {requested_host: pin_candidates[pin_index]}
        skipped_optional_pins = await add_optional_domain_pins(
            pinned_hosts, self.allowed_domains, resolver=self.resolver
        )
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
        last_navigation_response: Any = None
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
                context_options: dict[str, Any] = {
                    "accept_downloads": False,
                    "bypass_csp": False,
                    "java_script_enabled": True,
                    "service_workers": "block",
                    "user_agent": USER_AGENT,
                    "viewport": {"width": 1440, "height": 1000},
                }
                if self.storage_state_path:
                    context_options["storage_state"] = self.storage_state_path
                context = await browser.new_context(
                    **context_options,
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
                        validated_host, port = validate_url_syntax(request_url)
                        await self.resolver(validated_host, port, URLGuardPolicy())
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
                    nonlocal last_navigation_response
                    if response.request.is_navigation_request():
                        last_navigation_response = response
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
                dom_stability = await wait_for_dom_stability(page, minimum_wait_ms=self.settle_ms)
                interaction_log = await execute_interaction_steps(
                    page,
                    self.interaction_steps,
                    allowed_domains=self.allowed_domains,
                    robots_fetcher=self.robots_fetcher,
                    timeout_ms=self.timeout_ms,
                )
                if interaction_log:
                    dom_stability = await wait_for_dom_stability(
                        page, minimum_wait_ms=self.settle_ms
                    )
                final_url = normalize_browser_final_url(page.url)
                final_host = urlsplit(final_url).hostname or ""
                if final_host not in pinned_hosts or not domain_is_allowed(final_host, self.allowed_domains):
                    raise FetchFailure("browser_redirect_not_allowed", "browser navigated outside the pinned task host")
                validated_final_host, final_port = validate_url_syntax(final_url)
                await self.resolver(validated_final_host, final_port, URLGuardPolicy())
                final_robots = await self.robots_fetcher.check_robots(final_url)
                if not final_robots.decision.startswith("allow"):
                    raise FetchFailure("robots_denied", f"final URL robots decision: {final_robots.decision}")
                final_content_type = response_headers.get("content-type", "text/html").split(";", 1)[0].lower()
                if last_navigation_response is not None:
                    latest_headers = await last_navigation_response.all_headers()
                    latest_content_type = latest_headers.get("content-type", "").split(";", 1)[0].lower()
                    if latest_content_type:
                        final_content_type = latest_content_type
                        response_headers = latest_headers
                    status_code = last_navigation_response.status
                if final_content_type == "application/pdf" and last_navigation_response is not None:
                    body = await last_navigation_response.body()
                else:
                    html = await page.content()
                    body = html.encode("utf-8")
                cookie_replay: dict[str, Any] = {"attempted": False}
                if final_content_type == "application/pdf" and not body.lstrip().startswith(b"%PDF-"):
                    # Chrome's PDF extension exposes a small viewer HTML document
                    # instead of the protected response bytes. Reuse only the
                    # scoped challenge cookies through the guarded, DNS-pinned
                    # HTTP fetcher; cookie values are never logged or persisted.
                    cookies = await context.cookies(requested)
                    cookie_header = "; ".join(
                        f"{item['name']}={item['value']}"
                        for item in cookies
                        if item.get("name") and item.get("value")
                    )
                    cookie_replay = {
                        "attempted": bool(cookie_header),
                        "cookie_count": len(cookies),
                        "succeeded": False,
                    }
                    if cookie_header:
                        replayed = await self.robots_fetcher.fetch(
                            requested,
                            request_headers={
                                "Cookie": cookie_header,
                                "Referer": requested,
                                "Accept": "application/pdf,*/*;q=0.8",
                            },
                        )
                        if replayed.body.lstrip().startswith(b"%PDF-"):
                            body = replayed.body
                            final_content_type = "application/pdf"
                            status_code = replayed.status_code
                            cookie_replay["succeeded"] = True
                            cookie_replay["byte_count"] = len(body)
                if len(body) > self.max_bytes:
                    raise FetchFailure("content_too_large", f"rendered DOM exceeds {self.max_bytes} bytes")
                screenshot = await page.screenshot(full_page=False) if self.capture_screenshot else None
                interaction_discovery = interaction_discovery_payload(
                    discover_interactions(body, base_url=final_url)
                    if final_content_type == "text/html"
                    else []
                )
                if status_code >= 400:
                    raise FetchFailure("http_error", f"browser HTTP {status_code}", status_code=status_code)
                return BrowserPage(
                    requested_url=requested,
                    final_url=final_url,
                    redirect_chain=tuple(redirect_chain[:-1]),
                    status_code=status_code,
                    content_type=final_content_type,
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
                        "validated_requested_addresses": list(addresses),
                        "browser_pin_candidates": list(pin_candidates),
                        "selected_pin_index": pin_index,
                        "pinned_hosts": pinned_hosts,
                        "skipped_optional_pins": skipped_optional_pins,
                        "dom_stability": dom_stability,
                        "interaction_log": interaction_log,
                        "interaction_discovery": interaction_discovery,
                        "storage_state_loaded": bool(self.storage_state_path),
                        "allowed_request_count": allowed_requests,
                        "blocked_request_count": blocked_requests,
                        "browser_cookie_replay": cookie_replay,
                    },
                )
        except FetchFailure:
            raise
        except PlaywrightTimeoutError as error:
            raise FetchFailure("browser_timeout", f"browser exceeded {self.timeout_ms} ms") from error
        except PlaywrightError as error:
            raise FetchFailure("browser_error", f"{type(error).__name__}: {error}") from error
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
