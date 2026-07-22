from trusted_researcher.acquisition.social_connector import public_social_route


def test_reddit_thread_routes_to_public_json_representation() -> None:
    route = public_social_route("https://www.reddit.com/r/research/comments/abc123/example/")
    assert route is not None
    assert route.kind == "reddit_public_thread_json"
    assert route.url.startswith(
        "https://www.reddit.com/r/research/comments/abc123/example.json?"
    )
    assert "raw_json=1" in route.url
    assert "limit=500" in route.url


def test_non_thread_or_unsupported_social_url_is_not_rewritten() -> None:
    assert public_social_route("https://www.reddit.com/r/research/") is None


def test_public_social_article_and_post_routes_are_classified() -> None:
    assert public_social_route("https://x.com/example/status/123").kind == "x_public_post_browser_or_api"
    assert public_social_route("https://mp.weixin.qq.com/s?id=abc").kind == "wechat_public_account_article"
    assert public_social_route("https://bsky.app/profile/example.com/post/abc").kind == "bluesky_public_post"
