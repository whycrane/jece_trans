from __future__ import annotations

from core.pdf_models import RawTextBlock, rect_of

SENT_END = (".", "!", "?", "。", "！", "？", ":", "；", ";", "…")


def block_sort_key(block: RawTextBlock) -> tuple[int, int, float, float]:
    x0, y0 = block["bbox"][0], block["bbox"][1]
    column = int(x0 // 240)
    return (block["page"], column, y0, x0)


def is_continuation(prev: dict, block: RawTextBlock, page_dims: list[dict]) -> bool:
    if prev["text"].rstrip().endswith(SENT_END):
        return False
    last = prev["rects"][-1]
    x0, y0, _x1, y1 = block["bbox"]
    if block["page"] == last["page"]:
        vertical_gap = y0 - (last["y"] + last["h"])
        return abs(x0 - last["x"]) < 28 and -2 <= vertical_gap < max(20, block.get("size", 10) * 2)
    if block["page"] == last["page"] + 1:
        prev_h = page_dims[last["page"]]["h"]
        cur_h = page_dims[block["page"]]["h"]
        near_bottom = (last["y"] + last["h"]) > prev_h * 0.82
        near_top = y1 < cur_h * 0.22
        same_column = int(last["x"] // 240) == int(x0 // 240)
        aligned = abs(x0 - last["x"]) < 36
        return near_bottom and near_top and same_column and aligned
    return False


def group_body_paragraphs(blocks: list[RawTextBlock], page_dims: list[dict]) -> list[dict]:
    items: list[dict] = []
    for block in sorted(blocks, key=block_sort_key):
        rect = rect_of(block["page"], block["bbox"])
        if items and block["page"] == items[-1]["rects"][-1]["page"] and is_continuation(items[-1], block, page_dims):
            items[-1]["text"] += " " + block["text"]
            items[-1]["rects"].append(rect)
            continue
        for candidate in reversed(items):
            if candidate["rects"][-1]["page"] == block["page"] - 1 and is_continuation(candidate, block, page_dims):
                candidate["text"] += " " + block["text"]
                candidate["rects"].append(rect)
                break
        else:
            items.append({"type": "text", "text": block["text"], "rects": [rect], "size": block.get("size", 10)})
            continue
    return items
