"""Stable intermediate representation shared by parsing, translation and rendering."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


BLOCK_TYPES = {"title", "paragraph", "list", "table", "figure", "chart", "equation", "drawing"}
IR_SCHEMA_VERSION = 3
CONFIDENCE_LEVELS = {"high", "medium", "low", "failed"}
PAGE_PARSE_STATUSES = {"parsed", "partial", "failed"}
PAGE_TRANSLATION_DISPOSITIONS = {
    "translated", "image_only_skipped", "parse_failed", "no_translation_required",
}


@dataclass
class PageIR:
    index: int
    width: float
    height: float
    parse_status: str = "parsed"
    warnings: list[str] = field(default_factory=list)
    translation_disposition: str = "translated"

    def __post_init__(self):
        if self.parse_status not in PAGE_PARSE_STATUSES:
            self.parse_status = "parsed"
        self.warnings = [str(value) for value in (self.warnings or [])]
        if self.translation_disposition not in PAGE_TRANSLATION_DISPOSITIONS:
            self.translation_disposition = "translated"


@dataclass
class PageProfile:
    page: int
    kind: str
    text_chars: int
    image_ratio: float
    signals: list[str] = field(default_factory=list)


@dataclass
class BlockCandidate:
    service: str
    content: str
    bbox: list[float] = field(default_factory=list)
    structured_content: dict[str, Any] = field(default_factory=dict)
    raw_ref: str = ""

    def __post_init__(self):
        self.bbox = [float(value) for value in self.bbox[:4]]


@dataclass
class ConflictRecord:
    block_id: str
    kind: str
    services: list[str]
    status: str
    detail: str = ""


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
    candidates: list[BlockCandidate] = field(default_factory=list)
    final_source: str = ""
    confidence_level: str = "low"
    locked: bool = False
    coordinate_space: str = "normalized"

    def __post_init__(self):
        if self.type not in BLOCK_TYPES:
            self.type = "paragraph"
        self.bbox = [float(x) for x in (self.bbox or [0, 0, 0, 0])[:4]]
        self.confidence_level = (
            self.confidence_level if self.confidence_level in CONFIDENCE_LEVELS else "low"
        )
        if self.coordinate_space not in {"normalized", "native"}:
            self.coordinate_space = "normalized"
        self.candidates = [
            item if isinstance(item, BlockCandidate) else BlockCandidate(**item)
            for item in self.candidates
            if isinstance(item, (BlockCandidate, dict))
        ]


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
    schema_version: int = IR_SCHEMA_VERSION
    page_profiles: list[PageProfile] = field(default_factory=list)
    conflicts: list[ConflictRecord] = field(default_factory=list)
    stage_versions: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")

    @classmethod
    def from_dict(cls, data: dict) -> "DocumentIR":
        blocks = []
        for raw in data.get("blocks", []):
            value = dict(raw)
            value["candidates"] = [
                item if isinstance(item, BlockCandidate) else BlockCandidate(**item)
                for item in value.get("candidates", [])
                if isinstance(item, (BlockCandidate, dict))
            ]
            blocks.append(BlockIR(**value))
        return cls(
            parser_name=data["parser_name"], parser_version=data.get("parser_version", ""),
            source_hash=data["source_hash"], page_count=int(data.get("page_count", 0)),
            pages=[PageIR(**p) for p in data.get("pages", [])],
            blocks=blocks,
            warnings=list(data.get("warnings", [])),
            fallback_events=[FallbackEvent(**event) for event in data.get("fallback_events", [])],
            schema_version=int(data.get("schema_version", IR_SCHEMA_VERSION)),
            page_profiles=[PageProfile(**profile) for profile in data.get("page_profiles", [])],
            conflicts=[ConflictRecord(**conflict) for conflict in data.get("conflicts", [])],
            stage_versions={
                str(key): str(value) for key, value in (data.get("stage_versions") or {}).items()
            },
        )

    @classmethod
    def load(cls, path: Path) -> "DocumentIR":
        return cls.from_dict(json.loads(path.read_text(encoding="utf-8")))
