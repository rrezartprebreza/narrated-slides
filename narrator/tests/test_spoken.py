from app.tts import clean_for_speech


def test_sections_after_a_bracket_heading_are_not_read():
    assert clean_for_speech("Narration.\n\n[Sources]\nWHO 2024. https://who.int/x") == "Narration."
    assert clean_for_speech("[Sources]\nWHO 2024. https://who.int/x") == ""
    assert clean_for_speech("Narration.\n[Author notes]: reviewer asked for X") == "Narration."


def test_links_and_dois_are_skipped():
    text = "No diagnosis. Source: Esteva et al., Nature Medicine, 2019, doi:10.1038/s41591-018-0316-z."
    assert clean_for_speech(text) == "No diagnosis. Source: Esteva et al., Nature Medicine, 2019."
    assert clean_for_speech("See https://example.org/a?b=1 for more.") == "See for more."


def test_ordinary_text_is_untouched():
    assert clean_for_speech("Use [this] word.\nA dose of 10.5 mg stays.") == "Use [this] word. A dose of 10.5 mg stays."
