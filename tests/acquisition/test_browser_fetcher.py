import pytest
from pathlib import Path

from trusted_researcher.acquisition import browser_fetcher
from trusted_researcher.acquisition.http_fetcher import RobotsCheck
from trusted_researcher.acquisition.http_fetcher import FetchFailure
from trusted_researcher.acquisition.security import URLSecurityError


def test_default_browser_channel_uses_installed_windows_chrome(monkeypatch, tmp_path: Path) -> None:
    program_files = tmp_path / "Program Files"
    chrome = program_files / "Google/Chrome/Application/chrome.exe"
    chrome.parent.mkdir(parents=True)
    chrome.touch()
    monkeypatch.delenv("TR_BROWSER_CHANNEL", raising=False)
    monkeypatch.setenv("PROGRAMFILES", str(program_files))

    expected = "chrome" if browser_fetcher.os.name == "nt" else None
    assert browser_fetcher.default_browser_channel() == expected


def test_browser_pin_rules_bracket_ipv6_and_prefer_ipv4_candidates() -> None:
    assert browser_fetcher.host_resolver_rules(
        {"example.com": "2606:4700::1111"}
    ) == "MAP example.com [2606:4700::1111]"
    assert browser_fetcher.browser_pin_candidates(
        ("209.216.230.207", "2606:7100:1:67::26")
    ) == ("209.216.230.207",)


@pytest.mark.parametrize("value", ["chrome-error://chromewebdata/", "about:blank", "data:text/plain,error"])
def test_browser_internal_final_url_is_a_classified_failure(value: str) -> None:
    with pytest.raises(FetchFailure) as caught:
        browser_fetcher.normalize_browser_final_url(value)
    assert caught.value.code == "browser_invalid_final_url"


def test_browser_http_final_url_is_normalized() -> None:
    assert browser_fetcher.normalize_browser_final_url("https://Example.com/path#fragment") == (
        "https://example.com/path"
    )


@pytest.mark.asyncio
async def test_unresolvable_allowlist_root_does_not_block_pinned_subdomain(monkeypatch) -> None:
    async def fake_resolver(host: str, port: int):
        assert port == 443
        if host == "samr.gov.cn":
            raise URLSecurityError("hostname resolution failed: samr.gov.cn")
        return ("203.0.113.10",)

    monkeypatch.setattr(browser_fetcher, "resolve_and_validate_host", fake_resolver)
    pins = {"std.samr.gov.cn": "203.0.113.20"}
    skipped = await browser_fetcher.add_optional_domain_pins(pins, {"samr.gov.cn"})

    assert pins == {"std.samr.gov.cn": "203.0.113.20"}
    assert skipped == {"samr.gov.cn": "hostname resolution failed: samr.gov.cn"}


@pytest.mark.asyncio
async def test_resolvable_optional_root_is_pinned_for_same_site_redirect(monkeypatch) -> None:
    async def fake_resolver(host: str, port: int):
        assert (host, port) == ("cursor.com", 443)
        return ("76.76.21.21",)

    monkeypatch.setattr(browser_fetcher, "resolve_and_validate_host", fake_resolver)
    pins = {"www.cursor.com": "76.76.21.21"}
    skipped = await browser_fetcher.add_optional_domain_pins(pins, {"cursor.com"})

    assert pins["cursor.com"] == "76.76.21.21"
    assert skipped == {}


@pytest.mark.asyncio
async def test_browser_preflight_uses_injected_resilient_resolver() -> None:
    calls = []

    async def resilient_resolver(host: str, port: int, policy):
        calls.append((host, port, policy))
        return ("76.76.21.21", "76.76.21.22")

    class RobotsFetcher:
        async def check_robots(self, url: str) -> RobotsCheck:
            return RobotsCheck("https://docs.cursor.sh/robots.txt", "allow", 200, b"")

    fetcher = browser_fetcher.SafeBrowserFetcher(
        allowed_domains={"cursor.sh"},
        robots_fetcher=RobotsFetcher(),
        resolver=resilient_resolver,
    )
    requested, host, addresses, robots = await fetcher._preflight(
        "https://docs.cursor.sh/privacy"
    )

    assert requested == "https://docs.cursor.sh/privacy"
    assert host == "docs.cursor.sh"
    assert addresses == ("76.76.21.21", "76.76.21.22")
    assert robots.decision == "allow"
    assert calls[0][:2] == ("docs.cursor.sh", 443)


@pytest.mark.asyncio
async def test_dom_stability_requires_repeated_identical_visible_text() -> None:
    class FakePage:
        def __init__(self) -> None:
            self.values = iter(["loading", "loaded", "loaded", "loaded", "loaded"])
            self.waits: list[int] = []

        async def wait_for_timeout(self, milliseconds: int) -> None:
            self.waits.append(milliseconds)

        async def evaluate(self, expression: str) -> str:
            assert "innerText" in expression
            return next(self.values)

    page = FakePage()
    result = await browser_fetcher.wait_for_dom_stability(
        page, minimum_wait_ms=500, maximum_wait_ms=2_000, poll_ms=250, stable_polls=2
    )

    assert result == {"stabilized": True, "elapsed_ms": 1_250, "samples": 4, "visible_text_chars": 6}
    assert page.waits == [500, 250, 250, 250]


@pytest.mark.asyncio
async def test_explicit_browser_interactions_do_not_log_filled_secret(monkeypatch) -> None:
    monkeypatch.setenv("TEST_LOGIN_VALUE", "secret-value")

    class Locator:
        @property
        def first(self):
            return self

        async def wait_for(self, **kwargs):
            assert kwargs["state"] == "visible"

        async def fill(self, value, **_):
            assert value == "secret-value"

        async def get_attribute(self, name):
            assert name == "href"
            return None

        async def click(self, **_):
            return None

    class Page:
        url = "https://example.com/start"

        def locator(self, selector):
            assert selector in {"#login", "#continue"}
            return Locator()

        async def evaluate(self, expression):
            assert "scrollBy" in expression

        async def wait_for_timeout(self, _):
            return None

        async def wait_for_load_state(self, *_, **__):
            return None

    result = await browser_fetcher.execute_interaction_steps(
        Page(),
        (
            {"action": "wait_for", "selector": "#login"},
            {
                "action": "fill_from_env",
                "selector": "#login",
                "environment_variable": "TEST_LOGIN_VALUE",
            },
            {"action": "click", "selector": "#continue"},
            {"action": "scroll"},
        ),
        allowed_domains={"example.com"},
        robots_fetcher=object(),
        timeout_ms=1000,
    )
    assert len(result) == 4
    assert result[1]["value_persisted"] is False
    assert "secret-value" not in repr(result)
