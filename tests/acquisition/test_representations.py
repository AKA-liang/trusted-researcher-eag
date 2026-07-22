from trusted_researcher.acquisition.representations import alternate_representation_urls


def test_docs_page_gets_same_origin_markdown_candidate() -> None:
    assert alternate_representation_urls("https://cursor.com/docs/account/teams/pricing") == (
        "https://cursor.com/docs/account/teams/pricing.md",
    )


def test_non_document_page_does_not_guess_markdown() -> None:
    assert alternate_representation_urls("https://cursor.com/pricing") == ()
    assert alternate_representation_urls("https://example.com/report.pdf") == ()


def test_localized_page_gets_same_origin_canonical_path() -> None:
    assert alternate_representation_urls(
        "https://cursor.com/zh-Hant/help/security-and-privacy/privacy"
    ) == (
        "https://cursor.com/help/security-and-privacy/privacy",
        "https://cursor.com/zh-Hant/help/security-and-privacy/privacy.md",
    )
