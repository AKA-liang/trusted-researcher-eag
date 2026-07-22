from trusted_researcher.acquisition.github_connector import (
    github_followup_routes,
    github_primary_route,
)


def test_repository_routes_to_raw_readme_and_bounded_vertical_apis() -> None:
    route = github_primary_route("https://github.com/dzhng/deep-research")
    assert route is not None
    assert route.kind == "repository_readme"
    assert route.url == "https://raw.githubusercontent.com/dzhng/deep-research/HEAD/README.md"
    followups = github_followup_routes("https://github.com/dzhng/deep-research")
    assert [item.kind for item in followups] == [
        "repository_releases_api",
        "repository_commits_api",
        "repository_issues_api",
    ]


def test_issue_pull_release_and_blob_routes_are_deterministic() -> None:
    issue = github_primary_route("https://github.com/acme/repo/issues/42")
    pull = github_primary_route("https://github.com/acme/repo/pull/7")
    release = github_primary_route("https://github.com/acme/repo/releases/tag/v1.2.0")
    blob = github_primary_route("https://github.com/acme/repo/blob/main/docs/design.md")
    assert issue and issue.url == "https://api.github.com/repos/acme/repo/issues/42"
    assert pull and pull.url == "https://api.github.com/repos/acme/repo/pulls/7"
    assert release and release.url.endswith("/releases/tags/v1.2.0")
    assert blob and blob.url == "https://raw.githubusercontent.com/acme/repo/main/docs/design.md"
    assert [item.kind for item in github_followup_routes("https://github.com/acme/repo/pull/7")] == [
        "issue_comments_api",
        "pull_reviews_api",
    ]


def test_github_homepage_has_no_repository_followups() -> None:
    assert github_primary_route("https://github.com/") is None
    assert github_followup_routes("https://github.com/") == ()
