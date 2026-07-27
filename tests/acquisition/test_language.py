from trusted_researcher.acquisition.language import profile_language


def test_source_declaration_is_preserved_and_translation_is_explicit() -> None:
    profile = profile_language(
        "SK hynix는 2026년 사업보고서를 공시했다.",
        declared_languages=["ko-KR"],
        target_language="zh-CN",
    )
    assert profile.primary_language == "ko-KR"
    assert profile.decision_source == "source_declaration"
    assert profile.translation_required
    assert any(item.script == "Hangul" for item in profile.scripts)


def test_undeclared_latin_is_not_silently_called_english() -> None:
    profile = profile_language(
        "Rapport annuel et résultats financiers",
        target_language="zh-CN",
    )
    assert profile.primary_language == "und-Latin"
    assert profile.translation_required
    assert "language_requires_classifier_or_model_resolution" in profile.warnings


def test_mixed_world_scripts_are_marked_multilingual() -> None:
    profile = profile_language(
        "公司公告 회사 공시 официальный отчет",
        target_language="zh-CN",
    )
    assert profile.multilingual
    assert {item.script for item in profile.scripts} >= {"Han", "Hangul", "Cyrillic"}
