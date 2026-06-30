from core.pdf_classify import normalize_artifact_text, looks_like_title_block


def test_normalize_artifact_text_removes_page_numbers():
    assert normalize_artifact_text("Page 1 of 20") == "page <n> of <n>"
    assert normalize_artifact_text("Page 2 of 20") == "page <n> of <n>"


def test_title_block_keywords_are_preserved():
    assert looks_like_title_block("DWG NO. 123 REV 0 TITLE PIPING PLAN")
    assert looks_like_title_block("DRAWN CHECKED APPROVED SHEET 1")


def test_plain_body_text_is_not_title_block():
    assert not looks_like_title_block("Normal operating instructions for the pump.")
