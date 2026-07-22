"""Export evidence-preserving original/translated image pairs from DocumentIR."""
from __future__ import annotations

import json
import hashlib
import shutil
from dataclasses import dataclass
from pathlib import Path

import fitz

from core.document_ir import DocumentIR
from core.document_quality import requires_chinese


# A MinerU table may contain only a trusted snapshot when structured rows could
# not be recovered.  The asset_ref guard at every call site keeps ordinary text
# tables out of the image export path.
VISUAL_TYPES = {"figure", "chart", "drawing", "table"}


@dataclass
class ImagePairResult:
    directory: Path
    image_map: Path
    exported: list[str]
    failed: list[str]


def export_image_pairs(ir: DocumentIR, out_dir: Path, *, base_dir: Path) -> ImagePairResult:
    """Keep the source bitmap and create a separate Chinese overlay for every visual block."""
    original_dir = out_dir / "original"
    translated_dir = out_dir / "translated"
    original_dir.mkdir(parents=True, exist_ok=True)
    translated_dir.mkdir(parents=True, exist_ok=True)
    records: list[dict] = []
    exported: list[str] = []
    failed: list[str] = []
    used_names: set[str] = set()

    for block in ir.blocks:
        if block.type not in VISUAL_TYPES or not block.asset_ref:
            continue
        asset = _resolve_asset(base_dir, block.asset_ref)
        name = _unique_name(asset.name or f"{block.id}.png", used_names, block.id)
        labels = _label_map(block)
        record = {
            "block_id": block.id,
            "original": f"original/{name}",
            "translated": f"translated/{name}",
            "labels": labels,
            "render_modes": [],
            "status": "ok",
        }
        try:
            if not asset.is_file():
                raise FileNotFoundError(f"找不到图片资源：{block.asset_ref}")
            shutil.copy2(asset, original_dir / name)
            record["render_modes"] = _render_overlay(
                asset, translated_dir / name, block.structured_content, labels
            )
            exported.append(block.id)
        except Exception as exc:
            # Never discard a source visual just because overlay generation failed.
            if asset.is_file() and not (original_dir / name).exists():
                shutil.copy2(asset, original_dir / name)
            if (original_dir / name).exists():
                shutil.copy2(original_dir / name, translated_dir / name)
            message = f"图片译图生成失败，已保留原图和标注对照：{exc}"
            if message not in block.warnings:
                block.warnings.append(message)
            record.update(status="failed", error=message)
            failed.append(block.id)
        records.append(record)

    image_map = out_dir / "image-map.json"
    image_map.write_text(
        json.dumps({"schema_version": 1, "images": records}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return ImagePairResult(out_dir, image_map, exported, failed)


def export_original_images(ir: DocumentIR, out_dir: Path, *, base_dir: Path) -> ImagePairResult:
    """Copy trusted source visuals without generating translated overlays."""
    original_dir = out_dir / "original"
    original_dir.mkdir(parents=True, exist_ok=True)
    records: list[dict] = []
    exported: list[str] = []
    failed: list[str] = []
    names = original_image_name_map(ir)

    for block in sorted(ir.blocks, key=lambda value: (value.page, value.order, value.id)):
        if block.type not in VISUAL_TYPES or not block.asset_ref:
            continue
        record = {
            "block_id": block.id,
            "original": "",
            "translated": "",
            "status": "failed",
        }
        try:
            asset = _resolve_asset(base_dir, block.asset_ref)
            name = names[block.id]
            shutil.copy2(asset, original_dir / name)
            record.update(original=f"original/{name}", status="ok")
            exported.append(block.id)
        except (OSError, ValueError):
            record["error"] = "图片资源不可用或不在受信目录内"
            failed.append(block.id)
        records.append(record)

    image_map = out_dir / "image-map.json"
    image_map.write_text(
        json.dumps({"schema_version": 2, "images": records}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return ImagePairResult(out_dir, image_map, exported, failed)


def original_image_name_map(ir: DocumentIR) -> dict[str, str]:
    """Return the one deterministic source-image filename mapping used by exports."""
    result: dict[str, str] = {}
    used_names: set[str] = set()
    for block in sorted(ir.blocks, key=lambda value: (value.page, value.order, value.id)):
        if block.type not in VISUAL_TYPES or not block.asset_ref:
            continue
        result[block.id] = _unique_name(
            Path(block.asset_ref).name or f"{block.id}.png",
            used_names,
            block.id,
        )
    return result


def _resolve_asset(base_dir: Path, asset_ref: str) -> Path:
    candidate = Path(asset_ref)
    if candidate.is_absolute() or any(part == ".." for part in candidate.parts):
        raise ValueError("图片资源引用必须是受信目录内的相对路径")
    root = base_dir.resolve()
    resolved = (root / candidate).resolve()
    if root not in resolved.parents or resolved.is_symlink() or not resolved.is_file():
        raise ValueError("图片资源不在受信目录内")
    return resolved


def normalize_asset_ref(asset_root: Path, asset_ref: str) -> str:
    """Return a content-addressed, trusted relative asset reference."""
    source = _resolve_asset(asset_root, asset_ref)
    suffix = source.suffix.lower() if source.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"} else ".bin"
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    target_dir = asset_root / "assets"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{digest}{suffix}"
    if not target.exists():
        shutil.copy2(source, target)
    return f"assets/{target.name}"


def _unique_name(name: str, used: set[str], block_id: str) -> str:
    safe = Path(name).name or f"{block_id}.png"
    if safe in used:
        path = Path(safe)
        digest = hashlib.sha256(str(block_id).encode("utf-8")).hexdigest()[:10]
        suffix = path.suffix or ".png"
        candidate = f"{path.stem}-{digest}{suffix}"
        counter = 2
        while candidate in used:
            candidate = f"{path.stem}-{digest}-{counter}{suffix}"
            counter += 1
        safe = candidate
    used.add(safe)
    return safe


def _label_map(block) -> list[dict]:
    originals = block.structured_content.get("labels") or []
    translated = block.structured_content.get("translated_labels") or []
    result = []
    for index, raw in enumerate(originals):
        english = str(raw.get("text", "") if isinstance(raw, dict) else raw).strip()
        protected = not requires_chinese(english)
        chinese = english if protected else str(translated[index] if index < len(translated) else "").strip()
        result.append({"english": english, "chinese": chinese, "protected": protected})
    return result


def _render_overlay(asset: Path, destination: Path, structured: dict, labels: list[dict]) -> list[str]:
    pix = fitz.Pixmap(str(asset))
    source_width, source_height = pix.width, pix.height
    raw_labels = structured.get("labels") or []
    callouts: list[tuple[int, str, fitz.Rect]] = []
    modes: list[str] = []

    # Callouts get dedicated space so they never cover non-text drawing geometry.
    for index, mapped in enumerate(labels):
        if mapped["protected"] or not mapped["chinese"]:
            modes.append("unchanged" if mapped["protected"] else "label_table")
            continue
        raw = raw_labels[index] if index < len(raw_labels) else {}
        rect = _label_rect(raw, source_width, source_height)
        if rect is None or not _fits(mapped["chinese"], rect, 8.0):
            callouts.append((index + 1, mapped["chinese"], rect or fitz.Rect(0, 0, 1, 1)))
            modes.append("callout")
        else:
            modes.append("overlay")

    extra = len(callouts) * 34 + (12 if callouts else 0)
    pdf = fitz.open()
    page = pdf.new_page(width=source_width, height=source_height + extra)
    page.insert_image(fitz.Rect(0, 0, source_width, source_height), pixmap=pix)
    try:
        callout_lookup = {number: (text, rect) for number, text, rect in callouts}
        for index, mapped in enumerate(labels, start=1):
            if modes[index - 1] != "overlay":
                continue
            rect = _label_rect(raw_labels[index - 1], source_width, source_height)
            if rect is None:
                continue
            page.draw_rect(rect, color=(1, 1, 1), fill=(1, 1, 1), overlay=True)
            page.insert_textbox(
                rect, mapped["chinese"], fontname="china-s", fontsize=8,
                color=(0, 0, 0), overlay=True,
            )
        for row, (number, text, anchor) in enumerate(callouts):
            anchor_point = fitz.Point(max(4, anchor.x0), max(8, anchor.y0))
            page.draw_circle(anchor_point, 6, color=(0.1, 0.25, 0.75), fill=(1, 1, 1), overlay=True)
            page.insert_text(
                fitz.Point(anchor_point.x - 2.4, anchor_point.y + 2.5), str(number),
                fontsize=6, color=(0.1, 0.25, 0.75), overlay=True,
            )
            box = fitz.Rect(8, source_height + 8 + row * 34, source_width - 8, source_height + 36 + row * 34)
            page.draw_rect(box, color=(0.1, 0.25, 0.75), fill=(1, 1, 1), overlay=True)
            page.insert_textbox(
                box, f"{number}. {text}", fontname="china-s", fontsize=8,
                color=(0, 0, 0), overlay=True,
            )
        page.get_pixmap(alpha=False).save(destination)
    finally:
        pdf.close()
    return modes


def _label_rect(raw, width: float, height: float) -> fitz.Rect | None:
    if not isinstance(raw, dict):
        return None
    bbox = raw.get("bbox")
    if not isinstance(bbox, (list, tuple)) or len(bbox) < 4:
        return None
    try:
        x0, y0, x1, y1 = map(float, bbox[:4])
    except (TypeError, ValueError):
        return None
    if max(x0, x1) <= 1.0 and max(y0, y1) <= 1.0:
        x0, x1, y0, y1 = x0 * width, x1 * width, y0 * height, y1 * height
    elif x1 > width + 1 or y1 > height + 1:
        x0, x1, y0, y1 = x0 / 1000 * width, x1 / 1000 * width, y0 / 1000 * height, y1 / 1000 * height
    rect = fitz.Rect(max(0, x0), max(0, y0), min(width, x1), min(height, y1))
    return rect if rect.width >= 2 and rect.height >= 2 else None


def _fits(text: str, rect: fitz.Rect, font_size: float) -> bool:
    font = fitz.Font("china-s")
    lines = max(1, int(rect.height / (font_size * 1.35)))
    capacity = lines * max(1, int(rect.width / max(font_size, 1)))
    measured = font.text_length(text, fontsize=font_size)
    return len(text) <= capacity and measured <= rect.width * lines
