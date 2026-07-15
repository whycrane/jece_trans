"""Stable intermediate representation shared by parsing, translation and rendering."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


BLOCK_TYPES = {"title", "paragraph", "list", "table", "figure", "chart", "equation", "drawing"}


@dataclass
class PageIR:
    index: int
    width: float
    height: float


@dataclass
class BlockIR:
    id: str
    type: str
    page: int
    order: int
    bbox: list[float]
    angle: int = 0
    source: str = "mineru"
    confidence: float | None = None
    source_content: str = ""
    structured_content: dict[str, Any] = field(default_factory=dict)
    asset_ref: str = ""
    warnings: list[str] = field(default_factory=list)
    translation: Any = ""
    translation_status: str = "pending"

    def __post_init__(self):
        if self.type not in BLOCK_TYPES:
            self.type = "paragraph"
        self.bbox = [float(x) for x in (self.bbox or [0, 0, 0, 0])[:4]]


@dataclass
class FallbackEvent:
    service: str
    capability: str
    fallback: str
    message: str
    page: int | None = None
    block_id: str = ""


@dataclass
class DocumentIR:
    parser_name: str
    parser_version: str
    source_hash: str
    page_count: int
    pages: list[PageIR] = field(default_factory=list)
    blocks: list[BlockIR] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    fallback_events: list[FallbackEvent] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")

    @classmethod
    def from_dict(cls, data: dict) -> "DocumentIR":
        return cls(
            parser_name=data["parser_name"], parser_version=data.get("parser_version", ""),
            source_hash=data["source_hash"], page_count=int(data.get("page_count", 0)),
            pages=[PageIR(**p) for p in data.get("pages", [])],
            blocks=[BlockIR(**b) for b in data.get("blocks", [])],
            warnings=list(data.get("warnings", [])),
            fallback_events=[FallbackEvent(**event) for event in data.get("fallback_events", [])],
        )

    @classmethod
    def load(cls, path: Path) -> "DocumentIR":
        return cls.from_dict(json.loads(path.read_text(encoding="utf-8")))
