"""Excel 批量翻译：A 列英文 -> B 列中文，逐行严格对齐。

对齐保证：以**行号**为 key 打包发给模型，按行号写回 B 列；对齐由 key 决定，
而非输出顺序，从机制上消除「整列翻译错位」。批内失败拆条兜底，多批并发。
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Awaitable, Callable

from openpyxl import load_workbook
from openpyxl.styles import PatternFill

from config import settings
from core.glossary import build_glossary_prompt, load_glossary
from core.llm_client import global_sem, llm

# 翻译失败的 B 列单元格标黄，提示人工补译
FAILED_FILL = PatternFill("solid", fgColor="FFF2CC")

ProgressCb = Callable[[str, int, int], Awaitable[None] | None]  # (阶段文案, done, total)


async def _maybe_await(cb: ProgressCb | None, stage: str, done: int, total: int) -> None:
    if cb is None:
        return
    res = cb(stage, done, total)
    if asyncio.iscoroutine(res):
        await res


def _chunks(seq: list, size: int) -> list[list]:
    return [seq[i : i + size] for i in range(0, len(seq), size)]


async def translate_excel(
    src: Path, dst: Path, progress: ProgressCb | None = None
) -> dict:
    """翻译 src 的 A 列写入 B 列，保存到 dst。返回统计信息。"""
    await _maybe_await(progress, "读取表格…", 0, 0)
    # 同步解析放到线程池，避免阻塞事件循环（否则大文件解析时全服务卡住）
    if src.suffix.lower() == ".xlsm":
        raise ValueError("暂不支持保留宏的 XLSM 翻译，请另存为 XLSX 后上传")
    wb = await asyncio.to_thread(load_workbook, src)
    ws = wb.active

    # 收集 A 列非空单元格：{行号字符串: 英文}
    items: dict[str, str] = {}
    for row in range(1, ws.max_row + 1):
        val = ws.cell(row=row, column=1).value
        if val is not None and str(val).strip():
            items[str(row)] = str(val).strip()

    total = len(items)
    if total == 0:
        await asyncio.to_thread(wb.save, dst)
        return {"total": 0, "translated": 0, "failed": 0, "failed_rows": []}

    glossary = load_glossary()
    done = 0
    results: dict[str, str] = {}
    lock = asyncio.Lock()

    batches = _chunks(list(items.items()), settings.excel_batch_size)

    async def run_batch(batch: list[tuple[str, str]]) -> None:
        nonlocal done
        batch_map = dict(batch)
        gp = build_glossary_prompt(list(batch_map.values()), glossary)
        async with global_sem():
            try:
                got = await llm.translate_batch(batch_map, gp)
            except Exception:
                got = {}
            # 批内缺失的逐条兜底
            missing = [k for k in batch_map if k not in got]
            for k in missing:
                try:
                    got[k] = await llm.translate_text(batch_map[k], gp)
                except Exception:
                    got[k] = ""
        async with lock:
            results.update(got)
            done += len(batch_map)
            await _maybe_await(progress, "翻译", done, total)

    await asyncio.gather(*(run_batch(b) for b in batches))

    # 按行号写回 B 列；失败（空译文）的单元格标黄并记录行号
    failed_rows: list[int] = []
    for row_str, zh in results.items():
        cell = ws.cell(row=int(row_str), column=2)
        value = str(zh or "")
        if value[:1] in {"=", "+", "-", "@"}:
            value = "'" + value
        cell.value = value
        if not zh:
            cell.fill = FAILED_FILL
            failed_rows.append(int(row_str))
    failed_rows.sort()

    await _maybe_await(progress, "写回并保存…", 0, 0)
    dst.parent.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(wb.save, dst)
    return {
        "total": total,
        "translated": total - len(failed_rows),
        "failed": len(failed_rows),
        "failed_rows": failed_rows,
    }
