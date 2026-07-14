"""Structured engineering-domain detection and per-task terminology planning."""
from __future__ import annotations

import json
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Iterable, Mapping


DOMAIN_CONFIDENCE_THRESHOLD = 0.55
MAX_DOMAIN_SAMPLES = 24
MAX_SAMPLE_PHRASES = 6
MAX_SAMPLE_TEXT_CHARS = 160
MAX_PLAN_TEXTS = 96
MAX_PLAN_TEXT_CHARS = 320
MAX_REFERENCE_TERMS = 24
MAX_CONTEXT_PROMPT_CHARS = 60_000
MAX_CONTEXT_PROMPT_BYTES = 120_000


def _validate_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 必须是非空字符串")
    if value != value.strip():
        raise ValueError(f"{field} 不得包含首尾空白")
    return value


def _validate_string_tuple(value: Any, field: str, *, nonempty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, tuple):
        raise ValueError(f"{field} 必须是字符串元组")
    if any(not isinstance(item, str) or not item.strip() or item != item.strip() for item in value):
        raise ValueError(f"{field} 包含空值、非字符串或首尾空白")
    if nonempty and not value:
        raise ValueError(f"{field} 缺少必需值")
    return value


def _validate_confidence(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("confidence 必须是 0 到 1 之间的数字")
    value = float(value)
    if not 0 <= value <= 1:
        raise ValueError("confidence 必须是 0 到 1 之间的数字")
    return value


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
    return _validate_confidence(data.get("confidence"))


@dataclass(frozen=True)
class DomainProfile:
    industry: str
    disciplines: tuple[str, ...]
    document_type: str
    subdomains: tuple[str, ...]
    confidence: float
    evidence: tuple[str, ...]
    prompt_profile: str

    def __post_init__(self) -> None:
        _validate_text(self.industry, "industry")
        _validate_string_tuple(self.disciplines, "disciplines", nonempty=True)
        _validate_text(self.document_type, "document_type")
        _validate_string_tuple(self.subdomains, "subdomains")
        _validate_confidence(self.confidence)
        _validate_string_tuple(self.evidence, "evidence")
        _validate_text(self.prompt_profile, "prompt_profile")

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

# Stable API values for the optional advanced override.  The mapping lives in
# the domain layer so the upload API, worker and future UI cannot drift apart.
DOMAIN_OVERRIDE_PROFILES: Mapping[str, DomainProfile] = MappingProxyType({
    "general": CHEMICAL_GENERAL_PROFILE,
    "instrumentation": DomainProfile(
        "chemical_engineering", ("仪表与自控",), "engineering_document", (), 1.0,
        ("用户高级设置",), "化工工程：仪表与自控",
    ),
    "process": DomainProfile(
        "chemical_engineering", ("工艺",), "engineering_document", (), 1.0,
        ("用户高级设置",), "化工工程：工艺",
    ),
    "piping": DomainProfile(
        "chemical_engineering", ("管道",), "engineering_document", (), 1.0,
        ("用户高级设置",), "化工工程：管道",
    ),
    "equipment": DomainProfile(
        "chemical_engineering", ("设备",), "engineering_document", (), 1.0,
        ("用户高级设置",), "化工工程：设备",
    ),
    "electrical": DomainProfile(
        "chemical_engineering", ("电气",), "engineering_document", (), 1.0,
        ("用户高级设置",), "化工工程：电气",
    ),
    "civil": DomainProfile(
        "chemical_engineering", ("土建结构",), "engineering_document", (), 1.0,
        ("用户高级设置",), "化工工程：土建结构",
    ),
})


@dataclass(frozen=True)
class TaskTerm:
    source: str
    target: str
    category: str
    confidence: float
    protected: bool = False
    ambiguous: bool = False

    def __post_init__(self) -> None:
        _validate_text(self.source, "source")
        _validate_text(self.target, "target")
        _validate_text(self.category, "category")
        _validate_confidence(self.confidence)
        if not isinstance(self.protected, bool) or not isinstance(self.ambiguous, bool):
            raise ValueError("protected 和 ambiguous 必须是布尔值")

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

    def __post_init__(self) -> None:
        if not isinstance(self.terms, tuple) or any(not isinstance(term, TaskTerm) for term in self.terms):
            raise ValueError("terms 必须是 TaskTerm 元组")
        primary_by_source = {_term_key(term.source): term for term in self.terms}
        if len(primary_by_source) != len(self.terms):
            raise ValueError("terms 不得包含重复 source")
        if not isinstance(self.conflicts, Mapping):
            raise ValueError("conflicts 必须是只读映射")
        copied: dict[str, tuple[str, ...]] = {}
        for source, targets in self.conflicts.items():
            _validate_text(source, "conflict source")
            _validate_string_tuple(targets, "conflict targets", nonempty=True)
            if len(targets) < 2:
                raise ValueError("conflict targets 必须包含至少两个候选译文")
            primary = primary_by_source.get(_term_key(source))
            if primary is None or primary.target not in targets:
                raise ValueError("conflict 必须对应计划主术语并包含其译文")
            copied[source] = targets
        object.__setattr__(self, "conflicts", MappingProxyType(copied))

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
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if len(text) <= limit:
        return text
    boundary = max(text.rfind(" ", 0, limit + 1), text.rfind("\n", 0, limit + 1), text.rfind("\t", 0, limit + 1))
    return text[:boundary].rstrip() if boundary > 0 else ""


def _stratified(items: list[Any], limit: int) -> list[Any]:
    """Deterministically retain the first, last, and evenly spaced middle items."""
    if len(items) <= limit:
        return items
    if limit == 1:
        return items[:1]
    return [items[(index * (len(items) - 1)) // (limit - 1)] for index in range(limit)]


def _bounded_json(payload: dict[str, Any], shrink_order: tuple[str, ...]) -> str:
    """Serialize under hard character/byte ceilings while retaining stratified endpoints."""
    payload = dict(payload)
    for key in shrink_order:
        payload[key] = list(payload.get(key, []))
    while True:
        encoded = json.dumps(payload, ensure_ascii=False)
        if (len(encoded) <= MAX_CONTEXT_PROMPT_CHARS - 2_000
                and len(encoded.encode("utf-8")) <= MAX_CONTEXT_PROMPT_BYTES - 4_000):
            return encoded
        for key in shrink_order:
            values = payload[key]
            if len(values) > 2:
                payload[key] = _stratified(values, max(2, len(values) - max(1, len(values) // 8)))
                break
        else:
            raise ValueError("工程上下文元数据超过安全提示长度")


def _sample_records(samples: Iterable[Any]) -> list[dict[str, Any]]:
    records = []
    for sample in samples:
        if isinstance(sample, str):
            cleaned_sample = _clean_text(sample, MAX_SAMPLE_TEXT_CHARS)
            phrases = [cleaned_sample] if cleaned_sample else []
            raw: Mapping[str, Any] = {}
        elif isinstance(sample, Mapping):
            raw = sample
            phrases_value = raw.get("representative_phrases", raw.get("phrases", []))
            if isinstance(phrases_value, str):
                phrases_value = [phrases_value]
            phrases = [_clean_text(item, MAX_SAMPLE_TEXT_CHARS) for item in phrases_value[:MAX_SAMPLE_PHRASES]] if isinstance(phrases_value, (list, tuple)) else []
            phrases = [item for item in phrases if item]
        else:
            continue
        index = len(records) + 1
        records.append({
            "id": f"sample-{index:04d}",
            "file": _clean_text(raw.get("file", raw.get("filename", raw.get("file_name", ""))), MAX_SAMPLE_TEXT_CHARS),
            "sheet": _clean_text(raw.get("sheet", raw.get("sheet_name", "")), MAX_SAMPLE_TEXT_CHARS),
            "title": _clean_text(raw.get("title", ""), MAX_SAMPLE_TEXT_CHARS),
            "phrases": phrases,
        })
    return _stratified(records, MAX_DOMAIN_SAMPLES)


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
        + _bounded_json({"samples": _sample_records(samples)}, ("samples",))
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


def _profile_prompt(profile: DomainProfile) -> dict[str, Any]:
    def bounded(value: str, limit: int = MAX_SAMPLE_TEXT_CHARS) -> str:
        return _clean_text(value, limit)

    def bounded_tuple(values: tuple[str, ...], count: int) -> list[str]:
        return [item for value in _stratified(list(values), count)
                if (item := bounded(value))]

    return {
        "industry": bounded(profile.industry),
        "disciplines": bounded_tuple(profile.disciplines, 12),
        "document_type": bounded(profile.document_type),
        "subdomains": bounded_tuple(profile.subdomains, 12),
        "confidence": profile.confidence,
        "evidence": bounded_tuple(profile.evidence, 12),
        "prompt_profile": bounded(profile.prompt_profile),
    }


def _term_prompt(term: TaskTerm) -> dict[str, Any] | None:
    source = _clean_text(term.source, MAX_SAMPLE_TEXT_CHARS)
    target = _clean_text(term.target, MAX_SAMPLE_TEXT_CHARS)
    category = _clean_text(term.category, 80)
    if not source or not target or not category:
        return None
    return {
        "source": source,
        "target": target,
        "category": category,
        "confidence": term.confidence,
        "protected": term.protected,
        "ambiguous": term.ambiguous,
    }


def _merge_conflicts(plan: TaskTermPlan, inherited: Mapping[str, tuple[str, ...]]) -> TaskTermPlan:
    grouped: dict[str, tuple[str, list[str]]] = {}
    for conflicts in (plan.conflicts, inherited):
        for source, targets in conflicts.items():
            key = _term_key(source)
            display, values = grouped.setdefault(key, (source, []))
            values.extend(targets)
            grouped[key] = (display, values)

    merged: dict[str, tuple[str, ...]] = {}
    for source, values in grouped.values():
        primary = plan.lookup(source)
        if primary is None:
            continue
        targets = tuple(dict.fromkeys((primary.target, *values)))
        if len(targets) > 1:
            merged[primary.source] = targets
    return TaskTermPlan(plan.terms, merged)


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
        cleaned = _clean_text(text, MAX_PLAN_TEXT_CHARS)
        key = cleaned.casefold()
        if cleaned and key not in seen:
            seen.add(key)
            texts.append({"id": f"text-{len(texts) + 1:04d}", "text": cleaned})

    texts = _stratified(texts, MAX_PLAN_TEXTS)
    local_terms = _reference_terms(memory_terms, "memory", False) + _reference_terms(locked_terms, "locked", True)
    if not texts:
        return TaskTermPlan.from_terms(local_terms)

    system = (
        "你是工程翻译术语规划器。依据专业画像和代表性文本提出任务级英中术语，"
        "不得改写锁定术语。只返回严格 JSON 对象。"
    )
    prompt_terms = _stratified(local_terms, MAX_REFERENCE_TERMS)
    payload = {
        "domain_profile": _profile_prompt(profile),
        "texts": texts,
        "locked_terms": [item for term in prompt_terms if term.protected if (item := _term_prompt(term))],
        "memory_terms": [item for term in prompt_terms if not term.protected if (item := _term_prompt(term))],
    }
    user = (
        "返回 {\"terms\":[...]}。每项必需字段：source, target, category, "
        "confidence(0..1)；可选布尔字段 protected, ambiguous。\n"
        + _bounded_json(payload, ("memory_terms", "locked_terms", "texts"))
    )
    raw = await llm.structured_json(system, user, cfg=cfg, role="engineering_context_model")
    generated = TaskTermPlan.from_dict(raw)
    merged = TaskTermPlan.from_terms((*generated.terms, *local_terms))
    return _merge_conflicts(merged, generated.conflicts)
