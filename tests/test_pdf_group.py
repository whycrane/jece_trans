from core.pdf_group import group_body_paragraphs


def test_group_body_paragraphs_merges_wrapped_lines():
    blocks = [
        {"page": 0, "bbox": [72, 100, 300, 114], "text": "This sentence continues", "size": 10},
        {"page": 0, "bbox": [72, 116, 310, 130], "text": "onto the next visual line.", "size": 10},
    ]
    pages = [{"w": 595, "h": 842}]

    items = group_body_paragraphs(blocks, pages)

    assert len(items) == 1
    assert items[0]["type"] == "text"
    assert items[0]["text"] == "This sentence continues onto the next visual line."
    assert len(items[0]["rects"]) == 2


def test_group_body_paragraphs_does_not_merge_after_period():
    blocks = [
        {"page": 0, "bbox": [72, 100, 300, 114], "text": "First sentence.", "size": 10},
        {"page": 0, "bbox": [72, 116, 310, 130], "text": "Second sentence.", "size": 10},
    ]
    pages = [{"w": 595, "h": 842}]

    items = group_body_paragraphs(blocks, pages)

    assert [it["text"] for it in items] == ["First sentence.", "Second sentence."]


def test_group_body_paragraphs_merges_cross_page_continuation():
    blocks = [
        {"page": 0, "bbox": [72, 760, 300, 780], "text": "The paragraph continues", "size": 10},
        {"page": 1, "bbox": [72, 60, 300, 80], "text": "on the next page.", "size": 10},
    ]
    pages = [{"w": 595, "h": 842}, {"w": 595, "h": 842}]

    items = group_body_paragraphs(blocks, pages)

    assert len(items) == 1
    assert items[0]["text"] == "The paragraph continues on the next page."


def test_group_body_paragraphs_merges_wrapped_cross_page_same_column_with_intervening_left_column():
    blocks = [
        {"page": 0, "bbox": [320, 760, 520, 780], "text": "Right column continues", "size": 10},
        {"page": 1, "bbox": [72, 60, 220, 80], "text": "Left column starts.", "size": 10},
        {"page": 1, "bbox": [320, 60, 520, 80], "text": "on the next page", "size": 10},
        {"page": 1, "bbox": [320, 82, 520, 100], "text": "and wraps again.", "size": 10},
    ]
    pages = [{"w": 595, "h": 842}, {"w": 595, "h": 842}]

    items = group_body_paragraphs(blocks, pages)

    assert [it["text"] for it in items] == [
        "Right column continues on the next page and wraps again.",
        "Left column starts.",
    ]


def test_group_body_paragraphs_does_not_merge_cross_page_different_column():
    blocks = [
        {"page": 0, "bbox": [72, 760, 300, 780], "text": "The paragraph continues", "size": 10},
        {"page": 1, "bbox": [360, 60, 520, 80], "text": "Unrelated side column text.", "size": 10},
    ]
    pages = [{"w": 595, "h": 842}, {"w": 595, "h": 842}]

    items = group_body_paragraphs(blocks, pages)

    assert [it["text"] for it in items] == ["The paragraph continues", "Unrelated side column text."]


def test_group_body_paragraphs_sorts_blocks_by_page_column_and_y():
    blocks = [
        {"page": 0, "bbox": [300, 100, 500, 114], "text": "Right column", "size": 10},
        {"page": 0, "bbox": [72, 120, 220, 134], "text": "Left second.", "size": 10},
        {"page": 0, "bbox": [72, 80, 220, 94], "text": "Left first.", "size": 10},
    ]
    pages = [{"w": 595, "h": 842}]

    items = group_body_paragraphs(blocks, pages)

    assert [it["text"] for it in items] == ["Left first.", "Left second.", "Right column"]
