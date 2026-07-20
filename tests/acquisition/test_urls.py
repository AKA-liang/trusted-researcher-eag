import pytest

from trusted_researcher.acquisition.urls import normalize_url


def test_normalize_url_removes_tracking_and_fragment_and_sorts_query() -> None:
    assert normalize_url("HTTPS://Example.COM:443/a?utm_source=x&b=2&a=1#section") == (
        "https://example.com/a?a=1&b=2"
    )


def test_normalize_url_handles_idna_and_default_path() -> None:
    assert normalize_url("https://例子.测试") == "https://xn--fsqu00a.xn--0zwm56d/"


@pytest.mark.parametrize("url", ["file:///tmp/a", "https://user:secret@example.com/a", "https:///missing"])
def test_normalize_url_rejects_unsupported_urls(url: str) -> None:
    with pytest.raises(ValueError):
        normalize_url(url)
