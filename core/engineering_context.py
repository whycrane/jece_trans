"""Structured engineering-domain detection and per-task terminology planning."""
from __future__ import annotations

import json
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Iterable, Mapping


DOMAIN_CONFIDENCE_THRESHOLD = 0.55


def _required_text(data: Mapping[str, Any], field: str) -> str:
    value = data.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 必须是非空字符串")
    return value.strip()


def _string_tuple(data: Mapping[str, Any], field: str, *, nonempty: bool = False) -> tuple[str, ...]:
    value = data.get(field)
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{field} 必须是字符串数组")
    result = tuple(item.strip() for item in value if isinstance(item, str) and item.strip())
    if len(result) != len(value) or (nonempty and not result):
        raise ValueError(f"{field} 包含空值、非字符串或缺少必需值")
    return result


def _confidence(data: Mapping[str, Any]) -> float:
    value = data.get("confidence")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("confidence 必须是 0 到 1 之间的数字")
    value = float(value)
    if not 0 <= value <= 1:
        raise ValueError("confidence 必须是 0 到 1 之间的数字")
    return value


@dataclass(frozen=True)
class DomainProfile:
    industry: str
    disciplines: tuple[str, ...]
    document_type: str
    subdomains: tuple[str, ...]
    confidence: float
    evidence: tuple[str, ...]
    prompt_profile: str

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "DomainProfile":
        if not isinstance(data, Mapping):
            raise ValueError("领域识别结果必须是 JSON 对象")
        return cls(
            industry=_required_text(data, "industry"),
            disciplines=_string_tuple(data, "disciplines", nonempty=True),
            document_type=_required_text(data, "document_type"),
            subdomains=_string_tuple(data, "subdomains"),
            confidence=_confidence(data),
            evidence=_string_tuple(data, "evidence"),
            prompt_profile=_required_text(data, "prompt_profile"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "industry": self.industry,
            "disciplines": list(self.disciplines),
            "document_type": self.document_type,
            "subdomains": list(self.subdomains),
            "confidence": self.confidence,
            "evidence": list(self.evidence),
            "prompt_profile": self.prompt_profile,
        }


CHEMICAL_GENERAL_PROFILE = DomainProfile(
    industry="chemical_general",
    disciplines=("化工通用工程",),
    document_type="engineering_document",
    subdomains=(),
    confidence=0.0,
    evidence=(),
    prompt_profile="化工通用工程",
)


@dataclass(frozen=True)
class TaskTerm:
    source: str
    target: str
    category: str
    confidence: float
    protected: bool = False
    ambiguous: bool = False

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TaskTerm":
        if not isinstance(data, Mapping):
            raise ValueError("术语必须是 JSON 对象")
        protected = data.get("protected", False)
        ambiguous = data.get("ambiguous", False)
        if not isinstance(protected, bool) or not isinstance(ambiguous, bool):
            raise ValueError("protected 和 ambiguous 必须是布尔值")
        return cls(
            source=_required_text(data, "source"),
            target=_required_text(data, "target"),
            category=_required_text(data, "category"),
            confidence=_confidence(data),
            protected=protected,
            ambiguous=ambiguous,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "category": self.category,
            "confidence": self.confidence,
            "protected": self.protected,
            "ambiguous": self.ambiguous,
        }


def _term_key(source: str) -> str:
    return source.strip().casefold()


@dataclass(frozen=True)
class TaskTermPlan:
    terms: tuple[TaskTerm, ...]
    conflicts: Mapping[str, tuple[str, ...]]

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TaskTermPlan":
        if not isinstance(data, Mapping) or "terms" not in data:
            raise ValueError("术语计划必须包含 terms 数组")
        raw_terms = data["terms"]
        if not isinstance(raw_terms, (list, tuple)):
            raise ValueError("terms 必须是数组")
        return cls.from_terms(TaskTerm.from_dict(item) for item in raw_terms)

    @classmethod
    def from_terms(cls, terms: Iterable[TaskTerm]) -> "TaskTermPlan":
        grouped: dict[str, list[TaskTerm]] = {}
        key_order: list[str] = []
        for term in terms:
            if not isinstance(term, TaskTerm):
                raise ValueError("术语计划只能包含 TaskTerm")
            key = _term_key(term.source)
            if key not in grouped:
                grouped[key] = []
                key_order.append(key)
            grouped[key].append(term)

        primary_terms: list[TaskTerm] = []
        conflicts: dict[str, tuple[str, ...]] = {}
        for key in key_order:
            candidates = grouped[key]
            ranked = sorted(
                enumerate(candidates),
                key=lambda pair: (
                    pair[1].protected,
                    not pair[1].ambiguous,
                    pair[1].confidence,
                    -pair[0],
                ),
                reverse=True,
            )
            primary = ranked[0][1]
            primary_terms.append(primary)
            targets = tuple(dict.fromkeys(item.target for _, item in ranked))
            if len(targets) > 1:
                conflicts[primary.source] = targets
        return cls(tuple(primary_terms), MappingProxyType(conflicts))

    def lookup(self, source: str) -> TaskTerm | None:
        if not isinstance(source, str):
            return None
        key = _term_key(source)
        return next((term for term in self.terms if _term_key(term.source) == key), None)


def _clean_text(value: Any, limit: int = 500) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _sample_records(samples: Iterable[Any]) -> list[dict[str, Any]]:
    records = []
    for sample in samples:
        if isinstance(sample, str):
            phrases = [_clean_text(sample)] if sample.strip() else []
            raw: Mapping[str, Any] = {}
        elif isinstance(sample, Mapping):
            raw = sample
            phrases_value = raw.get("representative_phrases", raw.get("phrases", []))
            if isinstance(phrases_value, str):
                phrases_value = [phrases_value]
            phrases = [_clean_text(item) for item in phrases_value[:20]] if isinstance(phrases_value, (list, tuple)) else []
            phrases = [item for item in phrases if item]
        else:
            continue
        index = len(records) + 1
        records.append({
            "id": f"sample-{index:04d}",
            "file": _clean_text(raw.get("file", raw.get("filename", raw.get("file_name", ""))), 200),
            "sheet": _clean_text(raw.get("sheet", raw.get("sheet_name", "")), 200),
            "title": _clean_text(raw.get("title", ""), 300),
            "phrases": phrases,
        })
    return records


async def detect_domain(samples: Iterable[Any], llm, cfg: dict | None) -> DomainProfile:
    """Classify short representative samples; ambiguity always returns the chemical baseline."""
    system = (
        "你是工程文档领域分类器。仅依据给定元数据和代表性短语判断，"
        "返回指定字段的 JSON 对象；证据不足时降低 confidence，不要猜测无关专业。"
    )
    user = (
        "识别工程领域。必需字段：industry(string), disciplines(string[]), "
        "document_type(string), subdomains(string[]), confidence(number 0..1), "
        "evidence(string[]), prompt_profile(string，中文专业提示名)。\n"
        + json.dumps({"samples": _sample_records(samples)}, ensure_ascii=False, indent=2)
    )
    try:
        raw = await llm.structured_json(system, user, cfg=cfg, role="engineering_context_model")
        profile = DomainProfile.from_dict(raw)
    except Exception:
        return CHEMICAL_GENERAL_PROFILE
    return profile if profile.confidence >= DOMAIN_CONFIDENCE_THRESHOLD else CHEMICAL_GENERAL_PROFILE


def _reference_terms(value: Any, category: str, protected: bool) -> list[TaskTerm]:
    if value is None:
        return []
    if isinstance(value, Mapping):
        entries = value.items()
    else:
        entries = value
    result = []
    for entry in entries:
        if isinstance(entry, TaskTerm):
            term = entry
            result.append(TaskTerm(term.source, term.target, term.category, term.confidence,
                                   protected or term.protected, term.ambiguous))
        elif isinstance(entry, Mapping):
            term = TaskTerm.from_dict(entry)
            result.append(TaskTerm(term.source, term.target, term.category, term.confidence,
                                   protected or term.protected, term.ambiguous))
        else:
            try:
                source, target = entry
            except (TypeError, ValueError):
                raise ValueError(f"{category} 术语格式无效") from None
            result.append(TaskTerm(_required_text({"v": source}, "v"),
                                   _required_text({"v": target}, "v"), category, 1.0, protected, False))
    return result


async def plan_terms(
    unique_texts: Iterable[str],
    profile: DomainProfile,
    locked_terms: Any,
    memory_terms: Any,
    llm,
    cfg: dict | None,
) -> TaskTermPlan:
    """Build a validated task-local term plan, with locked terms taking precedence."""
    if not isinstance(profile, DomainProfile):
        raise ValueError("profile 必须是 DomainProfile")
    seen: set[str] = set()
    texts = []
    for text in unique_texts:
        cleaned = _clean_text(text)
        key = cleaned.casefold()
        if cleaned and key not in seen:
            seen.add(key)
            texts.append({"id": f"text-{len(texts) + 1:04d}", "text": cleaned})

    local_terms = _reference_terms(memory_terms, "memory", False) + _reference_terms(locked_terms, "locked", True)
    if not texts:
        return TaskTermPlan.from_terms(local_terms)

    system = (
        "你是工程翻译术语规划器。依据专业画像和代表性文本提出任务级英中术语，"
        "不得改写锁定术语。只返回严格 JSON 对象。"
    )
    payload = {
        "domain_profile": profile.to_dict(),
        "texts": texts,
        "locked_terms": [term.to_dict() for term in local_terms if term.protected],
        "memory_terms": [term.to_dict() for term in local_terms if not term.protected],
    }
    user = (
        "返回 {\"terms\":[...]}。每项必需字段：source, target, category, "
        "confidence(0..1)；可选布尔字段 protected, ambiguous。\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
    )
    raw = await llm.structured_json(system, user, cfg=cfg, role="engineering_context_model")
    generated = TaskTermPlan.from_dict(raw)
    return TaskTermPlan.from_terms((*generated.terms, *local_terms))
