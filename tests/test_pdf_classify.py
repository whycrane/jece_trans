from core.pdf_classify import mark_repeated_artifacts, normalize_artifact_text, looks_like_title_block


def test_normalize_artifact_text_removes_page_numbers():
    assert normalize_artifact_text("Page 1 of 20") == "page <n> of <n>"
    assert normalize_artifact_text("Page 2 of 20") == "page <n> of <n>"


def test_title_block_keywords_are_preserved():
    assert looks_like_title_block("DWG NO. 123 REV 0 TITLE PIPING PLAN")
    assert looks_like_title_block("DRAWN CHECKED APPROVED SHEET 1")


def test_plain_body_text_is_not_title_block():
    assert not looks_like_title_block("Normal operating instructions for the pump.")


def test_mark_repeated_artifacts_filters_footer_but_keeps_body():
    pages = [{"w": 595, "h": 842}, {"w": 595, "h": 842}]
    blocks = [
        {"page": 0, "bbox": [72, 812, 200, 824], "text": "Page 1 of 2", "size": 9},
        {"page": 1, "bbox": [72, 812, 200, 824], "text": "Page 2 of 2", "size": 9},
        {"page": 0, "bbox": [72, 200, 400, 214], "text": "Real body text.", "size": 10},
    ]

    body, artifacts = mark_repeated_artifacts(blocks, pages)

    assert [b["text"] for b in body] == ["Real body text."]
    assert len(artifacts) == 2


def test_mark_repeated_artifacts_preserves_title_block():
    pages = [{"w": 595, "h": 842}, {"w": 595, "h": 842}]
    blocks = [
        {"page": 0, "bbox": [300, 790, 560, 835], "text": "DWG NO A-1 REV 0 TITLE", "size": 8},
        {"page": 1, "bbox": [300, 790, 560, 835], "text": "DWG NO A-2 REV 0 TITLE", "size": 8},
    ]

    body, artifacts = mark_repeated_artifacts(blocks, pages)

    assert len(body) == 2
    assert artifacts == []


def test_mark_repeated_artifacts_preserves_title_block_neighbor_fields():
    pages = [{"w": 595, "h": 842}, {"w": 595, "h": 842}]
    blocks = [
        {"page": 0, "bbox": [300, 790, 470, 805], "text": "DWG NO A-1 TITLE", "size": 8},
        {"page": 0, "bbox": [475, 790, 540, 805], "text": "REV 0", "size": 8},
        {"page": 0, "bbox": [475, 808, 560, 823], "text": "SHEET 1 OF 20", "size": 8},
        {"page": 1, "bbox": [300, 790, 470, 805], "text": "DWG NO A-2 TITLE", "size": 8},
        {"page": 1, "bbox": [475, 790, 540, 805], "text": "REV 0", "size": 8},
        {"page": 1, "bbox": [475, 808, 560, 823], "text": "SHEET 2 OF 20", "size": 8},
    ]

    body, artifacts = mark_repeated_artifacts(blocks, pages)

    assert [b["text"] for b in body] == [b["text"] for b in blocks]
    assert artifacts == []


def test_sheet_page_footer_is_filtered_not_preserved_as_title_block():
    pages = [{"w": 595, "h": 842}, {"w": 595, "h": 842}]
    blocks = [
        {"page": 0, "bbox": [72, 812, 200, 824], "text": "Sheet 1 of 2", "size": 9},
        {"page": 1, "bbox": [72, 812, 200, 824], "text": "Sheet 2 of 2", "size": 9},
    ]

    body, artifacts = mark_repeated_artifacts(blocks, pages)

    assert body == []
    assert len(artifacts) == 2


def test_repeated_artifacts_require_distinct_pages():
    pages = [{"w": 595, "h": 842}, {"w": 595, "h": 842}]
    blocks = [
        {"page": 0, "bbox": [72, 812, 200, 824], "text": "Page 1 of 2", "size": 9},
        {"page": 0, "bbox": [72, 812, 200, 824], "text": "Page 1 of 2", "size": 9},
    ]

    body, artifacts = mark_repeated_artifacts(blocks, pages)

    assert len(body) == 2
    assert artifacts == []
