"""Build and verify deterministic, secret-free document translation packages."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import zipfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote

import fitz
from docx import Document
from jinja2 import Environment, FileSystemLoader, select_autoescape


REQUIRED_INPUT_ROLES = {
    "source", "layout_pdf", "reader_pdf", "editable_docx", "bilingual_web", "images",
}
OPTIONAL_INPUT_ROLES = {"translated_markdown"}
INPUT_ROLES = REQUIRED_INPUT_ROLES | OPTIONAL_INPUT_ROLES
REQUIRED_ROLES = REQUIRED_INPUT_ROLES | {"quality_html", "quality_json"}
ALLOWED_ROLES = REQUIRED_ROLES | OPTIONAL_INPUT_ROLES
_SENSITIVE_KEY = re.compile(
    r"(?:api.?key|access.?key|token|secret|password|credential|base.?url|endpoint|server|host|address|uri)$",
    re.IGNORECASE,
)
_ADDRESS = re.compile(r"(?:https?://|wss?://|\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b)", re.IGNORECASE)


@dataclass(frozen=True)
class PackageResult:
    root: Path
    manifest: Path
    quality_json: Path
    quality_html: Path
    zip_path: Path


@dataclass(frozen=True)
class PackageInput:
    source_name: str
    source_root: Path
    artifacts: dict[str, Path]
    quality: dict
    versions: dict[str, str]


@dataclass(frozen=True)
class ManifestVerification:
    ok: bool
    errors: tuple[str, ...] = ()


def build_package(value: PackageInput, output_root: Path) -> PackageResult:
    missing = sorted(REQUIRED_INPUT_ROLES - set(value.artifacts))
    unexpected = sorted(set(value.artifacts) - INPUT_ROLES)
    if missing or unexpected:
        raise ValueError(f"结果文件角色不完整：缺少={missing}，未知={unexpected}")
    source_root = value.source_root.resolve(strict=True)
    _validate_input_paths(value.artifacts, source_root)
    output_root.mkdir(parents=True, exist_ok=True)
    if any(output_root.iterdir()):
        raise ValueError("结果包目录必须为空")

    targets = _copy_inputs(value, output_root)
    quality = _public_copy(value.quality)
    versions = _public_copy(value.versions)
    quality_json = output_root / "quality-report.json"
    quality_json.write_text(json.dumps(quality, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    quality_html = output_root / "质量报告.html"
    _render_quality_html(quality, versions, quality_html)
    targets.update(quality_json=quality_json, quality_html=quality_html)

    for role, path in targets.items():
        _validate_artifact(role, path)
    records = [artifact_record(role, targets[role], output_root) for role in sorted(targets)]
    manifest_data = {
        "schema_version": 1,
        "source_name": Path(value.source_name).name,
        "versions": versions,
        "artifacts": records,
    }
    _assert_public_safe(manifest_data)
    manifest = output_root / "manifest.json"
    manifest.write_text(
        json.dumps(manifest_data, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8",
    )
    verification = verify_manifest(manifest)
    if not verification.ok:
        raise ValueError("结果包校验失败：" + "；".join(verification.errors))
    zip_path = output_root / f"{_safe_stem(value.source_name)}-翻译结果包.zip"
    _write_deterministic_zip(output_root, zip_path)
    zip_verification = verify_zip_against_manifest(zip_path, manifest)
    if not zip_verification.ok:
        zip_path.unlink(missing_ok=True)
        raise ValueError("结果包 ZIP 校验失败：" + "；".join(zip_verification.errors))
    return PackageResult(output_root, manifest, quality_json, quality_html, zip_path)


def artifact_record(role: str, path: Path, root: Path) -> dict:
    root_resolved = root.resolve(strict=True)
    if path.is_symlink():
        raise ValueError("结果包包含不安全路径")
    resolved = path.resolve(strict=True)
    try:
        relative = resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError("结果包包含越界路径") from exc
    if any(part == ".." for part in relative.parts) or _tree_has_symlink(resolved):
        raise ValueError("结果包包含不安全路径")
    return {
        "role": role,
        "path": relative.as_posix(),
        "sha256": _hash_path(resolved),
        "size": _path_size(resolved),
        "status": "ready",
    }


def verify_manifest(manifest_path: Path) -> ManifestVerification:
    errors: list[str] = []
    try:
        root = manifest_path.parent.resolve(strict=True)
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return ManifestVerification(False, (f"清单不可读取：{exc}",))
    records = data.get("artifacts")
    if not isinstance(records, list):
        return ManifestVerification(False, ("清单缺少 artifacts",))
    roles = {str(record.get("role")) for record in records if isinstance(record, dict)}
    if not REQUIRED_ROLES.issubset(roles):
        errors.append("清单角色不完整")
    if roles - ALLOWED_ROLES:
        errors.append("清单包含未知角色")
    for record in records:
        if not isinstance(record, dict):
            errors.append("清单包含非法记录")
            continue
        raw_path = str(record.get("path") or "")
        relative = Path(raw_path)
        if relative.is_absolute() or ".." in relative.parts:
            errors.append(f"路径不安全：{raw_path}")
            continue
        path = root / relative
        try:
            resolved = path.resolve(strict=True)
            resolved.relative_to(root)
        except (OSError, ValueError):
            errors.append(f"文件缺失或越界：{raw_path}")
            continue
        if path.is_symlink() or _tree_has_symlink(path):
            errors.append(f"路径含符号链接：{raw_path}")
            continue
        if _hash_path(resolved) != record.get("sha256"):
            errors.append(f"文件哈希不匹配：{raw_path}")
        if _path_size(resolved) != record.get("size"):
            errors.append(f"文件大小不匹配：{raw_path}")
    try:
        _assert_public_safe(data)
    except ValueError as exc:
        errors.append(str(exc))
    return ManifestVerification(not errors, tuple(errors))


def verify_zip_against_manifest(zip_path: Path, manifest_path: Path) -> ManifestVerification:
    manifest_result = verify_manifest(manifest_path)
    if not manifest_result.ok:
        return manifest_result
    errors: list[str] = []
    root = manifest_path.parent.resolve(strict=True)
    try:
        expected = {
            path.relative_to(root).as_posix(): (path.stat().st_size, _hash_path(path))
            for path in root.rglob("*")
            if path.is_file() and path.resolve() != zip_path.resolve()
        }
        with zipfile.ZipFile(zip_path) as archive:
            files = [item for item in archive.infolist() if not item.is_dir()]
            names = [item.filename for item in files]
            if len(names) != len(set(names)):
                errors.append("ZIP 包含重复文件名")
            for name in names:
                relative = Path(name)
                if relative.is_absolute() or ".." in relative.parts:
                    errors.append(f"ZIP 路径不安全：{name}")
            if set(names) != set(expected):
                missing = sorted(set(expected) - set(names))
                extra = sorted(set(names) - set(expected))
                errors.append(f"ZIP 成员不一致：缺少={missing}，多出={extra}")
            for item in files:
                if item.filename not in expected:
                    continue
                payload = archive.read(item)
                size, digest = expected[item.filename]
                if len(payload) != size or hashlib.sha256(payload).hexdigest() != digest:
                    errors.append(f"ZIP 文件校验失败：{item.filename}")
    except Exception as exc:
        errors.append(f"ZIP 无法读取：{exc}")
    return ManifestVerification(not errors, tuple(errors))


def _copy_inputs(value: PackageInput, root: Path) -> dict[str, Path]:
    targets = {
        "source": root / "source" / Path(value.source_name).name,
        "layout_pdf": root / "outputs" / "固定版中文.pdf",
        "reader_pdf": root / "outputs" / "完整阅读版.pdf",
        "editable_docx": root / "outputs" / "可编辑中文版.docx",
        "bilingual_web": root / "bilingual-web",
        "images": root / "images",
    }
    for role in ("source", "layout_pdf", "reader_pdf", "editable_docx"):
        target = targets[role]
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(value.artifacts[role], target)
    shutil.copytree(Path(value.artifacts["bilingual_web"]).parent, targets["bilingual_web"])
    shutil.copytree(Path(value.artifacts["images"]).parent, targets["images"])
    _write_deterministic_zip(targets["images"], targets["images"] / "图片对照.zip")
    if "translated_markdown" in value.artifacts:
        target = root / "outputs" / "中文译文.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        _copy_translated_markdown(value.artifacts["translated_markdown"], target, targets["images"], root)
        targets["translated_markdown"] = target
    return targets


def _validate_input_paths(artifacts: dict[str, Path], root: Path) -> None:
    for role, raw in artifacts.items():
        path = Path(raw)
        if path.is_symlink():
            raise ValueError(f"{role} 使用了不安全的符号链接")
        try:
            resolved = path.resolve(strict=True)
            resolved.relative_to(root)
        except (OSError, ValueError) as exc:
            raise ValueError(f"{role} 文件缺失或超出任务目录") from exc
        if _tree_has_symlink(resolved if resolved.is_dir() else resolved.parent):
            raise ValueError(f"{role} 路径包含符号链接")


def _validate_artifact(role: str, path: Path) -> None:
    if role in {"layout_pdf", "reader_pdf"}:
        try:
            with fitz.open(path) as pdf:
                if pdf.page_count < 1:
                    raise ValueError("PDF 没有页面")
                for page in pdf:
                    _ = page.rect
        except Exception as exc:
            raise ValueError(f"{role} PDF 无法读取：{exc}") from exc
    elif role == "source":
        _validate_source_document(path)
    elif role == "editable_docx":
        if not zipfile.is_zipfile(path):
            raise ValueError("可编辑 Word 不是有效的 DOCX")
        try:
            Document(path)
        except Exception as exc:
            raise ValueError(f"可编辑 Word 无法读取：{exc}") from exc
    elif role == "images":
        mapping = path / "image-map.json"
        try:
            data = json.loads(mapping.read_text(encoding="utf-8"))
            if not isinstance(data.get("images"), list):
                raise ValueError("images 必须为数组")
        except Exception as exc:
            raise ValueError(f"图片清单无效：{exc}") from exc
    elif role == "bilingual_web":
        _validate_offline_web(path)
    elif role == "quality_json":
        data = json.loads(path.read_text(encoding="utf-8"))
        _assert_public_safe(data)
    elif role == "quality_html":
        if "<html" not in path.read_text(encoding="utf-8").lower():
            raise ValueError("质量报告 HTML 无效")
    elif role == "translated_markdown":
        try:
            path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("中文译文 Markdown 不是 UTF-8") from exc
        _validate_markdown_images(path)


def _validate_source_document(path: Path) -> None:
    """Validate the original artifact according to the accepted library type."""
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        try:
            with fitz.open(path) as pdf:
                if pdf.page_count < 1:
                    raise ValueError("PDF 没有页面")
        except Exception as exc:
            raise ValueError(f"source PDF 无法读取：{exc}") from exc
    elif suffix == ".docx":
        try:
            Document(path)
        except Exception as exc:
            raise ValueError(f"source DOCX 无法读取：{exc}") from exc
    elif suffix in {".txt", ".md", ".markdown"}:
        try:
            path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("source TXT/Markdown 不是 UTF-8") from exc
    else:
        raise ValueError("source 文档类型不受支持")


def _validate_offline_web(directory: Path) -> None:
    index = directory / "index.html"
    content = index.read_text(encoding="utf-8")
    for target in re.findall(r"(?:src|href)\s*=\s*['\"]([^'\"]+)['\"]", content, re.IGNORECASE):
        if target.startswith(("#", "data:")):
            continue
        relative = Path(target)
        if relative.is_absolute() or ".." in relative.parts or _ADDRESS.search(target):
            raise ValueError(f"离线网页引用了非本地资源：{target}")
        if not (index.parent / relative).is_file():
            raise ValueError(f"离线网页资源缺失：{target}")


_MARKDOWN_IMAGE = re.compile(r"!\[([^]]*)]\(([^)]+)\)")


def _copy_translated_markdown(source: Path, target: Path, images: Path, root: Path) -> None:
    content = Path(source).read_text(encoding="utf-8")
    try:
        image_map = json.loads((images / "image-map.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        image_map = {"images": []}
    slots = [
        record
        for record in image_map.get("images") or []
        if isinstance(record, dict)
    ]
    legacy_index = 0

    def trusted_candidate(candidate: Path) -> Path | None:
        resolved = candidate.resolve()
        try:
            resolved.relative_to(root.resolve())
        except ValueError:
            return None
        return resolved if resolved.is_file() else None

    def rewrite(match: re.Match) -> str:
        nonlocal legacy_index
        alt, raw_url = match.group(1), unquote(match.group(2).strip())
        canonical = raw_url.startswith("../images/original/")
        candidate = trusted_candidate(target.parent / raw_url)
        if candidate is None and not canonical:
            record = slots[legacy_index] if legacy_index < len(slots) else None
            legacy_index += 1
            if record and record.get("status") == "ok" and record.get("original"):
                candidate = trusted_candidate(images / str(record["original"]))
        if candidate is None:
            return "> ⚠ 原始图片资源不可用"
        relative = Path("..") / candidate.relative_to(root.resolve())
        return f"![{alt}]({quote(relative.as_posix(), safe='/')})"

    target.write_text(_MARKDOWN_IMAGE.sub(rewrite, content), encoding="utf-8")


def _validate_markdown_images(path: Path) -> None:
    content = path.read_text(encoding="utf-8")
    root = path.parent.parent.resolve()
    for _alt, raw_url in _MARKDOWN_IMAGE.findall(content):
        relative = Path(unquote(raw_url.strip()))
        if relative.is_absolute() or ".." not in relative.parts:
            raise ValueError("中文译文 Markdown 图片路径无效")
        candidate = (path.parent / relative).resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise ValueError("中文译文 Markdown 图片路径越界") from exc
        if not candidate.is_file():
            raise ValueError("中文译文 Markdown 图片缺失")


def _render_quality_html(quality: dict, versions: dict, destination: Path) -> None:
    environment = Environment(
        loader=FileSystemLoader(Path(__file__).parents[1] / "web" / "templates"),
        autoescape=select_autoescape(["html"]),
    )
    template = environment.get_template("quality_report.html")
    destination.write_text(
        template.render(quality=quality, versions=versions), encoding="utf-8",
    )


def _public_copy(value):
    if isinstance(value, dict):
        return {
            str(key): _public_copy(item)
            for key, item in value.items()
            if not _SENSITIVE_KEY.search(str(key))
        }
    if isinstance(value, (list, tuple)):
        return [_public_copy(item) for item in value]
    if isinstance(value, str) and _ADDRESS.search(value):
        return "[已移除内部地址]"
    if isinstance(value, Path):
        return value.name
    return value


def _assert_public_safe(value, path: str = "root") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if _SENSITIVE_KEY.search(str(key)):
                raise ValueError(f"公开结果包含敏感字段：{path}.{key}")
            _assert_public_safe(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _assert_public_safe(item, f"{path}[{index}]")
    elif isinstance(value, str) and _ADDRESS.search(value):
        raise ValueError(f"公开结果包含服务地址：{path}")


def _hash_path(path: Path) -> str:
    digest = hashlib.sha256()
    if path.is_file():
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    for item in sorted(p for p in path.rglob("*") if p.is_file()):
        relative = item.relative_to(path).as_posix().encode("utf-8")
        digest.update(relative)
        digest.update(b"\0")
        digest.update(bytes.fromhex(_hash_path(item)))
    return digest.hexdigest()


def _path_size(path: Path) -> int:
    return path.stat().st_size if path.is_file() else sum(
        item.stat().st_size for item in path.rglob("*") if item.is_file()
    )


def _tree_has_symlink(path: Path) -> bool:
    return path.is_symlink() or (path.is_dir() and any(item.is_symlink() for item in path.rglob("*")))


def _safe_stem(name: str) -> str:
    value = re.sub(r"[^\w\u3400-\u9fff.-]+", "-", Path(name).stem, flags=re.UNICODE).strip(".-")
    return value[:80] or "document"


def _write_deterministic_zip(root: Path, destination: Path) -> None:
    files = sorted(
        item for item in root.rglob("*")
        if item.is_file() and item.resolve() != destination.resolve()
    )
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for path in files:
            info = zipfile.ZipInfo(path.relative_to(root).as_posix(), date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
