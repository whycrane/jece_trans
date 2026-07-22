"""Translate DocumentIR units with stable IDs, engineering-token protection and QA."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from copy import deepcopy
from pathlib import Path

import config_store
from config import settings
from openai import AsyncOpenAI
from core.document_ir import DocumentIR
from core.glossary import build_glossary_prompt, load_glossary
from core.llm_client import llm
from core.text_protection import placeholder_sequence, protect, restore
from core.translation_quality import validate_translation
from core.document_quality import is_real_chinese, requires_chinese
from core.engineering_context import detect_domain, plan_terms


PROMPT_VERSION = "document-ir-v3"
DOCX_PIPELINE_VERSION = "layout_docx:1"
DOCX_PROMPT_VERSION = "layout-docx-v1"

_PUBLIC_FAILURE_RULES = frozenset({
    "empty",
    "same_as_source",
    "numbers_changed",
    "tags_changed",
    "length_ratio",
    "ocr_low_confidence",
    "ocr_source_conflict",
    "protected_tokens_missing",
    "translation_failed",
    "quality_gate_failed",
})
_CJK = re.compile(r"[\u3400-\u9fff]")


def _public_failure_rule(value: object) -> str:
    rule = str(value or "")
    return rule if rule in _PUBLIC_FAILURE_RULES else "quality_gate_failed"


def _restore_relaxed(text: str, tokens: dict[str, str]) -> tuple[str, list[str]]:
    """Restore protected values without discarding an otherwise useful translation.

    Models occasionally omit a formula placeholder while translating the prose
    around it.  In fast delivery mode, retain that prose and append the exact
    protected value rather than reverting the whole unit to English.
    """
    restored, missing = restore(text, tokens)
    if missing:
        restored = " ".join(part for part in (restored.strip(), " ".join(missing)) if part)
    return restored, missing


def _contains_usable_chinese(source: str, translated: str) -> bool:
    return bool(
        translated
        and translated.strip() != source.strip()
        and _CJK.search(translated)
    )


class TranslationIncomplete(RuntimeError):
    def __init__(
        self,
        failed_ids: list[str],
        failure_rules: dict[str, list[str] | tuple[str, ...]] | None = None,
    ):
        self.failed_ids = tuple(dict.fromkeys(str(value) for value in failed_ids))
        supplied = failure_rules or {}
        self.failure_rules = {
            unit_id: tuple(dict.fromkeys(
                _public_failure_rule(rule)
                for rule in supplied.get(unit_id, ("translation_failed",))
            )) or ("translation_failed",)
            for unit_id in self.failed_ids
        }
        super().__init__(
            f"翻译模型调用失败，仍有{len(self.failed_ids)}个内容单元未得到真实中文译文"
        )


def glossary_fingerprint(glossary: dict | None = None) -> str:
    glossary = load_glossary() if glossary is None else glossary
    return hashlib.sha256(json.dumps(glossary, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def model_fingerprint(cfg: dict | None = None) -> str:
    cfg = cfg or config_store.get()
    profiles = cfg.get("model_profiles") or {}
    safe = {
        role: {key: value for key, value in (profiles.get(role) or {}).items() if key != "api_key"}
        for role in ("mineru_api", "translation_model")
    }
    return hashlib.sha256(json.dumps(safe, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def docx_model_fingerprint(cfg: dict) -> str:
    """Hash only non-secret settings that affect layout-DOCX translation."""
    profiles = cfg.get("model_profiles") if isinstance(cfg.get("model_profiles"), dict) else {}
    selected = {}
    for role in ("translation_model",):
        profile = profiles.get(role) if isinstance(profiles.get(role), dict) else {}
        selected[role] = {key: value for key, value in profile.items() if key != "api_key"}
    selected["runtime"] = {
        "temperature": cfg.get("temperature"), "json_mode": cfg.get("json_mode"),
        "use_mock": cfg.get("use_mock"),
    }
    return hashlib.sha256(json.dumps(selected, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def version_signature(ir: DocumentIR, cfg: dict | None = None, glossary: dict | None = None) -> str:
    payload = "|".join([
        ir.source_hash, ir.parser_name, ir.parser_version, model_fingerprint(cfg),
        glossary_fingerprint(glossary), PROMPT_VERSION,
    ])
    return hashlib.sha256(payload.encode()).hexdigest()


def translation_units(ir: DocumentIR) -> tuple[dict[str, str], dict[str, tuple]]:
    texts, slots = {}, {}
    for block in ir.blocks:
        if block.type in {"title", "paragraph", "equation"} and block.source_content.strip():
            texts[block.id] = block.source_content
            slots[block.id] = (block, "text")
        elif block.type == "list":
            for idx, value in enumerate(block.structured_content.get("items") or []):
                key = f"{block.id}:list:{idx}"
                texts[key], slots[key] = str(value), (block, "list", idx)
        elif block.type == "table":
            rows = block.structured_content.get("rows") or []
            for ri, row in enumerate(rows):
                for ci, value in enumerate(row):
                    if str(value).strip():
                        key = f"{block.id}:cell:{ri}:{ci}"
                        texts[key], slots[key] = str(value), (block, "cell", ri, ci)
            for idx, value in enumerate(block.structured_content.get("caption") or []):
                if str(value).strip():
                    key = f"{block.id}:caption:{idx}"
                    texts[key], slots[key] = str(value), (block, "caption", idx)
        elif block.type in {"figure", "chart", "drawing"}:
            for idx, value in enumerate(block.structured_content.get("caption") or []):
                if str(value).strip():
                    key = f"{block.id}:caption:{idx}"
                    texts[key], slots[key] = str(value), (block, "caption", idx)
            for idx, value in enumerate(block.structured_content.get("footnote") or []):
                if str(value).strip():
                    key = f"{block.id}:footnote:{idx}"
                    texts[key], slots[key] = str(value), (block, "footnote", idx)
            for idx, label in enumerate(block.structured_content.get("labels") or []):
                value = label.get("text") if isinstance(label, dict) else str(label)
                if value:
                    key = f"{block.id}:label:{idx}"
                    texts[key], slots[key] = value, (block, "label", idx)
            analysis = str(block.structured_content.get("analysis") or "")
            if analysis:
                key = f"{block.id}:analysis"
                texts[key], slots[key] = analysis, (block, "analysis")
    return texts, slots


async def translate_ir(ir: DocumentIR, progress=None, cancelled=lambda: False,
                       raw_dir: Path | None = None, *, cfg: dict | None = None,
                       glossary: dict | None = None,
                       allow_partial_delivery: bool = False) -> tuple[DocumentIR, dict]:
    cfg = deepcopy(cfg) if cfg is not None else config_store.get()
    glossary = deepcopy(glossary) if glossary is not None else load_glossary()
    output = deepcopy(ir)
    units, slots = translation_units(output)
    if output.parser_name == "four-model-fusion":
        unlocked = [key for key, slot in slots.items() if not slot[0].locked]
        if unlocked:
            raise TranslationIncomplete(
                unlocked, {key: ["translation_failed"] for key in unlocked}
            )
    contexts = {
        key: protect(value).text
        for key, value in _unit_contexts(output, slots).items()
    }
    protected = {key: protect(value) for key, value in units.items()}
    gp, context_stats = await _task_translation_context(units, glossary, cfg)
    from core.model_profiles import role_limit
    translatable = {
        key: value for key, value in protected.items() if requires_chinese(units[key])
    }
    batches = _make_batches(translatable, settings.doc_chunk_chars)
    got: dict[str, str] = {}
    if raw_dir:
        raw_dir.mkdir(parents=True, exist_ok=True)
    for batch_no, batch in enumerate(batches):
        if cancelled():
            raise asyncio.CancelledError
        payload = {key: translatable[key].text for key in batch}
        context_prompt = _context_prompt(batch, contexts)
        try:
            async with role_limit("translation_model", cfg):
                batch_result = await llm.translate_batch(
                    payload, gp + context_prompt,
                    cfg=cfg,
                    raw_cb=(lambda raw, n=batch_no: (raw_dir / f"translation-batch-{n:04d}.txt").write_text(raw, encoding="utf-8")) if raw_dir else None,
                )
            for key in batch:
                candidate = batch_result.get(key, "")
                expected = tuple(protected[key].tokens)
                if candidate and (
                    allow_partial_delivery
                    or placeholder_sequence(candidate) == expected
                ):
                    got[key] = candidate
        except Exception:
            # A failed model request is isolated to its units; item fallback below can recover.
            pass
    failed = []
    untranslated = []
    failure_rules: dict[str, list[str]] = {}
    for idx, (key, source) in enumerate(units.items()):
        if cancelled():
            raise asyncio.CancelledError
        needs_translation = requires_chinese(source)
        translated = got.get(key, "") if needs_translation else protected[key].text
        if needs_translation and not translated:
            try:
                async with role_limit("translation_model", cfg):
                    translated = await llm.translate_text(
                        protected[key].text, gp + _context_prompt([key], contexts),
                        cfg=cfg,
                        raw_cb=(lambda raw, k=key: (raw_dir / f"translation-fallback-{hashlib.sha256(k.encode()).hexdigest()[:16]}.txt").write_text(raw, encoding="utf-8")) if raw_dir else None,
                    )
            except Exception:
                translated = ""
        if needs_translation and translated and not allow_partial_delivery and (
            placeholder_sequence(translated) != tuple(protected[key].tokens)
        ):
            translated = ""
        missing_model_translation = needs_translation and not translated
        if needs_translation and not translated:
            untranslated.append(key)
        if allow_partial_delivery:
            translated, missing = _restore_relaxed(translated, protected[key].tokens)
        else:
            translated, missing = restore(translated, protected[key].tokens)
        issues = validate_translation(source, translated, glossary)
        block = slots[key][0]
        persistent_issues = []
        if block.source == "unlimited" or (block.confidence is not None and block.confidence < 0.65):
            persistent_issues.append("ocr_low_confidence")
        if any("结构冲突" in warning for warning in block.warnings):
            persistent_issues.append("ocr_source_conflict")
        issues.extend(persistent_issues)
        if missing:
            issues.append("protected_tokens_missing")
        if issues:
            try:
                reviewed = await _review_flagged(source, translated, issues, cfg)
            except Exception:
                reviewed = ""
            if reviewed:
                review_issues = validate_translation(source, reviewed, glossary)
                review_issues.extend(persistent_issues)
                if len(review_issues) <= len(issues):
                    translated, issues = reviewed, review_issues
        usable = (
            _contains_usable_chinese(source, translated)
            if allow_partial_delivery else is_real_chinese(source, translated)
        )
        if not usable and "translation_failed" not in issues:
            issues.append("translation_failed")
            if key not in untranslated:
                untranslated.append(key)
        if missing and not allow_partial_delivery and key not in untranslated:
            untranslated.append(key)
        if (
            not allow_partial_delivery
            and any(issue in {"numbers_changed", "tags_changed", "length_ratio", "english_residue"} for issue in issues)
            and key not in untranslated
        ):
            untranslated.append(key)
        if key in untranslated:
            if missing_model_translation or "translation_failed" in issues:
                failure_rules[key] = ["translation_failed"]
            elif missing:
                failure_rules[key] = ["protected_tokens_missing"]
            else:
                failure_rules[key] = [
                    issue
                    for issue in issues
                    if issue in {"numbers_changed", "tags_changed", "length_ratio", "english_residue"}
                ] or ["quality_gate_failed"]
            # Fast-path delivery must never publish a fabricated translation.
            # Keep the locked source text for units that received no valid
            # model output, and make the exception visible in every export.
            if missing_model_translation or "translation_failed" in issues or missing:
                translated, _ = restore(protected[key].text, protected[key].tokens)
                if "翻译失败，已保留原文" not in issues:
                    issues.append("翻译失败，已保留原文")
        # Formula variables (for example Re, ln and sin) are expected English
        # residue.  Keep them out of user-facing red warnings in fast mode.
        visible_issues = (
            [issue for issue in issues if issue != "english_residue"]
            if allow_partial_delivery else issues
        )
        assign_translation(slots[key], translated, visible_issues)
        if issues:
            failed.append({"id": key, "issues": issues})
        if progress:
            value = progress("翻译与质量检查…", idx + 1, len(units))
            if hasattr(value, "__await__"):
                await value
    if untranslated:
        if not allow_partial_delivery:
            raise TranslationIncomplete(untranslated, failure_rules)
        output.warnings.append(
            f"{len(untranslated)}个内容单元未得到可靠译文，已保留原文并标记需复核"
        )
    return output, {
        "total": len(units), "failed": len(failed), "failed_units": failed,
        "untranslated": len(untranslated), "untranslated_units": untranslated,
        "partial_delivery": bool(untranslated),
        "test_only": bool(cfg.get("use_mock")),
        **context_stats,
    }


async def _task_translation_context(
    units: dict[str, str], glossary: dict[str, str], cfg: dict
) -> tuple[str, dict]:
    base_prompt = build_glossary_prompt(list(units.values()), glossary)
    if not cfg.get("enable_document_context") or cfg.get("use_mock"):
        return base_prompt, {
            "domain": {"prompt_profile": "化工通用工程", "confidence": 0.0},
            "term_plan": {"term_count": len(glossary), "conflict_count": 0},
        }
    profile = await detect_domain(list(units.values()), llm, cfg)
    try:
        term_plan = await plan_terms(
            units.values(), profile, glossary, (), llm, cfg
        )
        planned = {term.source: term.target for term in term_plan.terms}
        merged = {**planned, **glossary}
        term_prompt = build_glossary_prompt(list(units.values()), merged)
        conflicts = len(term_plan.conflicts)
    except Exception:
        merged = dict(glossary)
        term_prompt = base_prompt
        conflicts = 0
    profile_prompt = (
        "文档专业画像："
        f"{profile.prompt_profile}；文档类型：{profile.document_type}；"
        f"专业：{'、'.join(profile.disciplines)}。\n"
    )
    return profile_prompt + term_prompt, {
        "domain": profile.to_dict(),
        "term_plan": {"term_count": len(merged), "conflict_count": conflicts},
    }


def _unit_contexts(ir: DocumentIR, slots: dict[str, tuple]) -> dict[str, str]:
    ordered = sorted(ir.blocks, key=lambda b: (b.page, b.order))
    position = {id(block): idx for idx, block in enumerate(ordered)}
    sections: dict[int, str] = {}
    current = ""
    for block in ordered:
        if block.type == "title" and block.source_content:
            current = block.source_content
        sections[id(block)] = current
    result = {}
    for key, slot in slots.items():
        block, kind, *indexes = slot
        pieces = [f"章节:{sections.get(id(block), '')}"] if sections.get(id(block)) else []
        if kind == "cell":
            rows = block.structured_content.get("rows") or []
            ri, ci = indexes
            if rows and ci < len(rows[0]):
                pieces.append(f"列头:{rows[0][ci]}")
            if ri < len(rows) and rows[ri]:
                pieces.append(f"行头:{rows[ri][0]}")
        elif kind in {"text", "list"}:
            idx = position.get(id(block), 0)
            if idx and ordered[idx - 1].type in {"paragraph", "title"}:
                pieces.append(f"上文:{ordered[idx - 1].source_content[:120]}")
            if idx + 1 < len(ordered) and ordered[idx + 1].type == "paragraph":
                pieces.append(f"下文:{ordered[idx + 1].source_content[:120]}")
        result[key] = "；".join(x for x in pieces if not x.endswith(":"))
    return result


def _context_prompt(keys: list[str], contexts: dict[str, str]) -> str:
    rows = [f"- {key}: {contexts[key]}" for key in keys if contexts.get(key)]
    if not rows:
        return ""
    return "以下上下文只用于消歧，不要把上下文本身写入译文：\n" + "\n".join(rows) + "\n"


def _make_batches(protected: dict, limit: int) -> list[list[str]]:
    batches: list[list[str]] = []
    current: list[str] = []
    size = 0
    for key, item in protected.items():
        weight = len(item.text) + len(key) + 16
        if current and size + weight > max(256, limit):
            batches.append(current)
            current, size = [], 0
        current.append(key)
        size += weight
    if current:
        batches.append(current)
    return batches


async def _review_flagged(source: str, draft: str, issues: list[str], cfg: dict) -> str:
    from core.model_profiles import get_profile
    profile = get_profile("text_review_model", cfg)
    if not profile.get("enabled") or not profile.get("base_url") or not profile.get("model"):
        return ""
    client = AsyncOpenAI(base_url=profile["base_url"], api_key=profile.get("api_key") or "EMPTY",
                         timeout=float(profile.get("timeout") or 60), max_retries=0)
    from core.model_profiles import role_limit
    async with role_limit("text_review_model", cfg):
        response = await client.chat.completions.create(
            model=profile["model"], temperature=0,
            messages=[
                {"role": "system", "content": "你是石油化工技术译文复核员。只输出修正后的中文译文，数字、位号、单位和标准号必须与原文完全一致。"},
                {"role": "user", "content": f"原文：{source}\n初译：{draft}\n检查问题：{','.join(issues)}"},
            ],
        )
    return (response.choices[0].message.content or "").strip()


def assign_translation(slot: tuple, value: str, issues: list[str]) -> None:
    block, kind, *indexes = slot
    if issues:
        block.translation_status = "warning"
    elif block.translation_status != "warning":
        block.translation_status = "done"
    if issues:
        block.warnings.extend(x for x in issues if x not in block.warnings)
    if kind == "text":
        block.translation = value
    elif kind == "list":
        values = block.structured_content.setdefault("translated_items", [""] * len(block.structured_content.get("items", [])))
        values[indexes[0]] = value
    elif kind == "cell":
        rows = block.structured_content.get("rows") or []
        target = block.structured_content.setdefault("translated_rows", [[""] * len(r) for r in rows])
        target[indexes[0]][indexes[1]] = value
    elif kind == "label":
        labels = block.structured_content.get("labels") or []
        target = block.structured_content.setdefault("translated_labels", [""] * len(labels))
        target[indexes[0]] = value
    elif kind == "analysis":
        block.structured_content["translated_analysis"] = value
    elif kind == "caption":
        source = block.structured_content.get("caption") or []
        target = block.structured_content.setdefault("translated_caption", [""] * len(source))
        target[indexes[0]] = value
    elif kind == "footnote":
        source = block.structured_content.get("footnote") or []
        target = block.structured_content.setdefault("translated_footnote", [""] * len(source))
        target[indexes[0]] = value
