from trusted_researcher.acquisition import ocr_languages


def test_query_languages_select_only_installed_models(monkeypatch) -> None:
    monkeypatch.setattr(
        ocr_languages,
        "installed_tesseract_languages",
        lambda executable: ("chi_sim", "eng", "jpn", "kor"),
    )
    selection = ocr_languages.select_ocr_language(
        {"ko-KR", "ja-JP", "zh-CN"},
        executable="fixture-tesseract",
    )
    assert selection.selected_models == ["jpn", "kor", "chi_sim"]
    assert selection.installed_model_count == 4
    assert selection.unavailable_requested_models == []


def test_traditional_chinese_uses_traditional_model(monkeypatch) -> None:
    monkeypatch.setattr(
        ocr_languages,
        "installed_tesseract_languages",
        lambda executable: ("chi_sim", "chi_tra", "eng"),
    )
    selection = ocr_languages.select_ocr_language(
        ["zh-TW"],
        executable="fixture-tesseract",
    )
    assert selection.selected == "chi_tra+eng"
