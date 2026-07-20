import asyncio

import pytest

from trusted_researcher.acquisition.security import URLSecurityError, resolve_and_validate_url, validate_url_syntax


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/",
        "http://[::1]/",
        "http://localhost/",
        "http://service.local/",
        "https://user:password@example.com/",
        "https://example.com:8443/",
        "file:///etc/passwd",
    ],
)
def test_url_guard_rejects_local_credentials_and_ports(url: str) -> None:
    with pytest.raises(URLSecurityError):
        validate_url_syntax(url)


def test_url_guard_accepts_global_literal() -> None:
    assert asyncio.run(resolve_and_validate_url("https://1.1.1.1/path")) == (
        "1.1.1.1",
        443,
        ("1.1.1.1",),
    )
