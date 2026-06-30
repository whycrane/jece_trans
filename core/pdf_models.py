from __future__ import annotations

from typing import Literal, TypedDict


class RectDict(TypedDict):
    page: int
    x: float
    y: float
    w: float
    h: float


class RawTextBlock(TypedDict):
    page: int
    bbox: list[float]
    text: str
    size: float


PdfItemType = Literal["text", "table", "figure", "repeated_artifact"]


def rect_of(page: int, bbox: list[float] | tuple[float, float, float, float]) -> RectDict:
    x0, y0, x1, y1 = bbox
    return {"page": page, "x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0}


def bbox_from_rect(rect: RectDict) -> tuple[float, float, float, float]:
    return (rect["x"], rect["y"], rect["x"] + rect["w"], rect["y"] + rect["h"])
