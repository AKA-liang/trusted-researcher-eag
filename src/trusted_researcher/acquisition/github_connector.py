"""Deterministic public GitHub web-to-API/raw routing."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote, urlsplit

from .urls import normalize_url


@dataclass(frozen=True, slots=True)
class GitHubRoute:
    url: str
    kind: str


def github_primary_route(url: str) -> GitHubRoute | None:
    """Map a public GitHub page to its full-content API or raw representation."""

    normalized = normalize_url(url)
    parts = urlsplit(normalized)
    if (parts.hostname or "").casefold() != "github.com":
        return None
    segments = [segment for segment in parts.path.split("/") if segment]
    if len(segments) < 2:
        return None
    owner, repo = segments[0], segments[1].removesuffix(".git")
    api_root = f"https://api.github.com/repos/{quote(owner)}/{quote(repo)}"
    if len(segments) == 2:
        return GitHubRoute(
            url=f"https://raw.githubusercontent.com/{quote(owner)}/{quote(repo)}/HEAD/README.md",
            kind="repository_readme",
        )
    area = segments[2].casefold()
    if area in {"issues", "pull"} and len(segments) >= 4 and segments[3].isdigit():
        number = segments[3]
        endpoint = "issues" if area == "issues" else "pulls"
        return GitHubRoute(url=f"{api_root}/{endpoint}/{number}", kind=f"{area}_api")
    if area == "releases" and len(segments) >= 5 and segments[3].casefold() == "tag":
        tag = quote("/".join(segments[4:]), safe="")
        return GitHubRoute(url=f"{api_root}/releases/tags/{tag}", kind="release_api")
    if area in {"commit", "commits"} and len(segments) >= 4:
        return GitHubRoute(url=f"{api_root}/commits/{quote(segments[3], safe='')}", kind="commit_api")
    if area == "blob" and len(segments) >= 5:
        ref = quote(segments[3], safe="")
        path = "/".join(quote(segment, safe="") for segment in segments[4:])
        return GitHubRoute(
            url=f"https://raw.githubusercontent.com/{quote(owner)}/{quote(repo)}/{ref}/{path}",
            kind="repository_file",
        )
    if area == "tree" and len(segments) >= 4:
        ref = quote(segments[3], safe="")
        path = "/".join(quote(segment, safe="") for segment in segments[4:])
        suffix = f"/{path}" if path else ""
        return GitHubRoute(url=f"{api_root}/contents{suffix}?ref={ref}", kind="repository_tree_api")
    return None


def github_followup_routes(url: str) -> tuple[GitHubRoute, ...]:
    """Return bounded repository-level vertical endpoints, not an unbounded crawl."""

    normalized = normalize_url(url)
    parts = urlsplit(normalized)
    if (parts.hostname or "").casefold() != "github.com":
        return ()
    segments = [segment for segment in parts.path.split("/") if segment]
    if len(segments) < 2:
        return ()
    owner, repo = segments[0], segments[1].removesuffix(".git")
    root = f"https://api.github.com/repos/{quote(owner)}/{quote(repo)}"
    if len(segments) >= 4 and segments[2].casefold() in {"issues", "pull"} and segments[3].isdigit():
        number = segments[3]
        routes = [GitHubRoute(f"{root}/issues/{number}/comments", "issue_comments_api")]
        if segments[2].casefold() == "pull":
            routes.append(GitHubRoute(f"{root}/pulls/{number}/reviews", "pull_reviews_api"))
        return tuple(routes)
    if len(segments) != 2:
        return ()
    return (
        GitHubRoute(f"{root}/releases?per_page=30", "repository_releases_api"),
        GitHubRoute(f"{root}/commits?per_page=30", "repository_commits_api"),
        GitHubRoute(f"{root}/issues?state=all&per_page=30", "repository_issues_api"),
    )
