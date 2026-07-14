"""专家术语库：加载 + 按需注入到提示词。

v1 轻量实现：terms.json 为 {"english": "中文"}。翻译某批文本前，挑出文本中
实际出现的术语，拼成「术语对照」片段注入提示词，提升一致性。空库时无副作用。
为后续「人工校对译文沉淀为词库」预留数据结构，暂不做管理界面。
"""
from __future__ import annotations

import json
from pathlib import Path

from config import GLOSSARY_PATH


def load_glossary(path: Path = GLOSSARY_PATH) -> dict[str, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items() if k and v}
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return {}


def build_glossary_prompt(texts: list[str], glossary: dict[str, str] | None = None) -> str:
    """从给定文本中挑出命中的术语，生成注入片段；无命中返回空串。"""
    glossary = load_glossary() if glossary is None else glossary
    if not glossary:
        return ""
    haystack = "\n".join(texts).lower()
    hits = {en: zh for en, zh in glossary.items() if en.lower() in haystack}
    if not hits:
        return ""
    lines = "\n".join(f"- {en} => {zh}" for en, zh in hits.items())
    return (
        "请严格遵循以下专业术语对照表（左英文右中文），出现时必须采用右侧译法：\n"
        f"{lines}\n"
    )
