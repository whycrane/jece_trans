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
