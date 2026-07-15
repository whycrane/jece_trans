"""FastAPI 入口：
- 普通用户：Excel / 文档 上传 -> 后台异步翻译 -> 进度查询 -> 下载（无需登录）。
- 管理员：LDAP 登录且具备管理员权限后，在 /admin 配置大模型（base_url/api_key/model/mock 等），运行时生效。
"""
from __future__ import annotations

import asyncio
import json
import logging
import tempfile
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

import config_store
import jobs
from config import BASE_DIR, OUTPUT_DIR, UPLOAD_DIR, settings
from core.doc_translator import SUPPORTED as DOC_EXTS
from core.doc_translator import translate_document
from core.engineering_context import DomainProfile, TaskTermPlan
from core.excel_translator import translate_excel
from core.bbox_client import detect_text_boxes
from core.llm_client import llm
from core.model_profiles import public_profiles
from core.ocr_adapters import paddle_region, unlimited_pages, vision_review
from core.mineru_client import parse_document
from auth import AuthenticationRequired, current_admin, current_user
from database import get_db, init_db
from document_api import router as document_router
from engineering_excel_api import (
    cleanup_engineering_trash,
    cleanup_expired_engineering_excel,
    router as engineering_excel_router,
)
from legacy_cleanup import cleanup_legacy_jobs
from upload_limit import UploadBodyLimitMiddleware

MASK = "********"

app = FastAPI(title="PID 翻译工具")
app.add_middleware(
    SessionMiddleware, secret_key=settings.session_secret, same_site="lax",
    https_only=settings.session_https_only,
)
app.add_middleware(
    UploadBodyLimitMiddleware,
    max_file_bytes=settings.max_upload_mb * 1024 * 1024,
    overhead_bytes=1024 * 1024,
    paths={"/api/engineering-excel", "/api/documents", "/api/excel", "/api/document"},
)


def _is_api_path(path: str) -> bool:
    return path == "/api" or path.startswith("/api/")


def _accept_preference(accept: str, target: str) -> tuple[float, int, int] | None:
    target_type, _ = target.split("/", 1)
    best = None
    for index, raw_item in enumerate(accept.split(",")):
        parts = [part.strip() for part in raw_item.split(";")]
        media_type = parts[0].lower()
        quality = 1.0
        for parameter in parts[1:]:
            key, separator, value = parameter.partition("=")
            if separator and key.strip().lower() == "q":
                try:
                    quality = float(value.strip())
                except ValueError:
                    quality = 0.0
        if not 0.0 <= quality <= 1.0:
            quality = 0.0
        if media_type == target:
            specificity = 2
        elif media_type == f"{target_type}/*":
            specificity = 1
        elif media_type == "*/*":
            specificity = 0
        else:
            continue
        candidate = (quality, specificity, -index)
        if best is None or specificity > best[1]:
            best = candidate
    return best


def _prefers_html(accept: str) -> bool:
    explicit_html = _accept_preference(accept, "text/html")
    if explicit_html is None or explicit_html[1] != 2 or explicit_html[0] <= 0:
        return False
    json_preference = _accept_preference(accept, "application/json")
    if json_preference is None or json_preference[0] <= 0:
        return True
    if explicit_html[0] != json_preference[0]:
        return explicit_html[0] > json_preference[0]
    return explicit_html[2] > json_preference[2]


@app.exception_handler(AuthenticationRequired)
async def authentication_required_response(request: Request, exc: AuthenticationRequired):
    """Redirect eligible browser pages while preserving API/session 401 responses."""
    if (
        request.method == "GET"
        and _prefers_html(request.headers.get("accept", ""))
        and not _is_api_path(request.url.path)
    ):
        return RedirectResponse("/login", status_code=303)
    return JSONResponse(
        {"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers
    )

# 安全：部署前若仍用默认本地管理员密码/会话密钥，醒目告警
if settings.admin_password == "admin" or settings.session_secret == "change-me-please":
    logging.getLogger("uvicorn.error").warning(
        "⚠️  检测到默认 ADMIN_PASSWORD 或 SESSION_SECRET！"
        "请在 .env 中改成自己的值再部署，或关闭 LOCAL_AUTH。"
    )
app.mount("/static", StaticFiles(directory=BASE_DIR / "web" / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "web" / "templates")
app.state.templates = templates
app.include_router(document_router)
app.include_router(engineering_excel_router)

# 持有后台翻译任务的强引用，防止 asyncio 提前回收
_bg_tasks: set = set()
# job_id -> 翻译任务，供「停止」接口取消
_tasks: dict[str, asyncio.Task] = {}


def _spawn(coro, job_id: str | None = None) -> None:
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    if job_id:
        _tasks[job_id] = task
        task.add_done_callback(lambda _t, jid=job_id: _tasks.pop(jid, None))


# Database-driven cleanup only.  Persistent document/task storage must never be
# swept by directory mtime because an old file can still be actively referenced.
def _clean_old(active_legacy_ids: tuple[str, ...] | None = None) -> None:
    try:
        cleanup_expired_engineering_excel(reason="scheduled")
    except Exception as err:
        logging.getLogger("uvicorn.error").warning("工程 Excel 清理失败：%s", err)
    try:
        cleanup_engineering_trash()
    except Exception as err:
        logging.getLogger("uvicorn.error").warning("工程 Excel 暂存清理失败：%s", type(err).__name__)
    try:
        cleanup_legacy_jobs(active_ids=active_legacy_ids if active_legacy_ids is not None else tuple(_tasks))
    except Exception as err:
        logging.getLogger("uvicorn.error").warning("旧临时任务清理失败：%s", type(err).__name__)
    try:
        from database import SessionLocal
        from document_store import purge_expired_content
        from task_queue import reconcile_rq_tasks
        with SessionLocal() as db:
            purge_expired_content(db)
        reconcile_rq_tasks()
    except Exception as err:  # cleanup failure must not stop the service
        logging.getLogger("uvicorn.error").warning("回收站清理失败：%s", err)


async def _cleanup_loop() -> None:
    while True:
        # Snapshot on the event-loop thread; the cleanup worker never iterates a
        # dict concurrently mutated by asyncio task callbacks.
        await asyncio.to_thread(_clean_old, tuple(_tasks))
        await asyncio.sleep(300)


@app.on_event("startup")
async def _start_cleanup() -> None:
    await asyncio.to_thread(init_db)
    _spawn(_cleanup_loop())


# ===================== 普通用户：翻译 =====================
def _page_ctx(active: str) -> dict:
    cfg = config_store.get()
    status = _model_status(cfg)
    ocr_status = _ocr_status(cfg)
    return {
        "mock": cfg["use_mock"],
        "model": cfg["model"],
        "model_status": status,
        "ocr_status": ocr_status,
        "active": active,
    }


def _model_status(cfg: dict) -> dict:
    """Human-facing connection state. Configuration alone never means connected."""
    if cfg.get("use_mock"):
        return {"key": "mock", "label": "MOCK", "class": "mock", "detail": "当前使用占位译文"}
    if not (cfg.get("base_url") or "").strip() or not (cfg.get("model") or "").strip():
        return {"key": "missing", "label": "未配置", "class": "missing", "detail": "缺少网关地址或模型"}
    status = cfg.get("connection_status") or "unverified"
    if status == "connected":
        return {"key": "connected", "label": "已连接", "class": "connected", "detail": "最近一次测试成功"}
    if status == "failed":
        return {
            "key": "failed",
            "label": "连接失败",
            "class": "failed",
            "detail": cfg.get("connection_error") or "最近一次测试失败",
        }
    return {"key": "unverified", "label": "未验证", "class": "unverified", "detail": "保存后尚未测试连接"}


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return RedirectResponse("/documents" if request.session.get("user_id") else "/login", status_code=307)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/ready")
async def ready():
    from production import readiness
    state = await asyncio.to_thread(readiness)
    status = 200 if all(state.values()) else 503
    return JSONResponse({"status": "ready" if status == 200 else "not_ready", "components": state}, status_code=status)


@app.get("/excel", response_class=HTMLResponse)
async def excel_page(request: Request, user=Depends(current_user)):
    return templates.TemplateResponse(request, "excel.html", {**_page_ctx("excel"), "user": user})


@app.get("/document", response_class=HTMLResponse)
async def document_page(request: Request, user=Depends(current_user)):
    return RedirectResponse("/documents", status_code=307)


async def _save_upload(upload: UploadFile, job_id: str) -> Path:
    data = await upload.read()
    max_bytes = settings.max_upload_mb * 1024 * 1024
    if len(data) > max_bytes:
        raise HTTPException(413, f"文件超过 {settings.max_upload_mb} MB 上限，请压缩或分批上传。")
    ext = Path(upload.filename or "").suffix.lower()
    dst = UPLOAD_DIR / f"{job_id}{ext}"
    await asyncio.to_thread(dst.write_bytes, data)
    return dst


@app.post("/api/excel")
async def api_excel(file: UploadFile = File(...), user=Depends(current_user)):
    if not (file.filename or "").lower().endswith((".xlsx", ".xlsm")):
        raise HTTPException(400, "请上传 .xlsx 文件")
    job_id = jobs.create("excel", file.filename or "input.xlsx", user.id)
    src = await _save_upload(file, job_id)
    out = OUTPUT_DIR / f"{job_id}_{Path(file.filename).stem}_translated.xlsx"

    async def run():
        try:
            stats = await translate_excel(
                src, out, progress=lambda s, d, t: jobs.set_progress(job_id, s, d, t)
            )
            jobs.finish(job_id, {"result": out}, stats)
        except asyncio.CancelledError:
            jobs.mark_cancelled(job_id)
            raise
        except Exception as err:  # noqa: BLE001
            jobs.fail(job_id, str(err))

    _spawn(run(), job_id)
    return {"job_id": job_id}


@app.post("/api/document")
async def api_document(file: UploadFile = File(...), mode: list[str] = Form(["reader"]), user=Depends(current_user)):
    ext = Path(file.filename or "").suffix.lower()
    if ext not in DOC_EXTS:
        raise HTTPException(400, f"支持的格式：{', '.join(sorted(DOC_EXTS))}")
    modes = mode or ["reader"]   # 多选；reader/layout/pure 由 translate_document 按格式归一
    if ext != ".pdf" and "images" in modes:
        raise HTTPException(400, "翻译图片仅支持 PDF 文件")
    job_id = jobs.create("document", file.filename or f"input{ext}", user.id)
    src = await _save_upload(file, job_id)

    async def run():
        try:
            out = await translate_document(
                src, OUTPUT_DIR / job_id, modes=modes,
                progress=lambda s, d, t: jobs.set_progress(job_id, s, d, t),
            )
            total = out.pop("total", 0)
            jobs.finish(job_id, out, {"total": total})
        except asyncio.CancelledError:
            jobs.mark_cancelled(job_id)
            raise
        except Exception as err:  # noqa: BLE001
            logging.getLogger("uvicorn.error").warning(
                "遗留文档翻译失败 job_id=%s type=%s", job_id, type(err).__name__
            )
            public_error = (
                "Word 文档翻译失败，请检查文件或模型配置后重试"
                if ext == ".docx" else "文档翻译失败，请检查文件或模型配置后重试"
            )
            jobs.fail(job_id, public_error)

    _spawn(run(), job_id)
    return {"job_id": job_id}


@app.get("/api/jobs/{job_id}")
async def api_job(job_id: str, user=Depends(current_user)):
    _require_legacy_job(job_id, user)
    view = jobs.public_view(job_id)
    if not view:
        raise HTTPException(404, "任务不存在")
    return JSONResponse(view)


@app.post("/api/jobs/{job_id}/cancel")
async def api_job_cancel(job_id: str, user=Depends(current_user)):
    job = _require_legacy_job(job_id, user)
    if job["status"] == "running":
        task = _tasks.get(job_id)
        if task:
            task.cancel()
        jobs.mark_cancelled(job_id)
    return JSONResponse(jobs.public_view(job_id))


@app.get("/api/download/{job_id}/{variant}")
async def api_download(job_id: str, variant: str, user=Depends(current_user)):
    _require_legacy_job(job_id, user)
    path = jobs.output_path(job_id, variant)
    if not path or not path.exists() or path.is_dir():
        raise HTTPException(404, "结果不存在")
    job = jobs.get(job_id)
    base = Path(job["filename"]).stem if job else "result"
    suffix = {"result": "_译文", "translated": "_中文", "pure": "_中文", "bilingual": "_中英对照", "images": "_翻译图片"}.get(variant, "")
    return FileResponse(path, filename=f"{base}{suffix}{path.suffix}")


# ---- 交互式中英对照查看 ----
def _viewer_dir(job_id: str) -> Path:
    vdir = jobs.output_path(job_id, "viewer")
    if not vdir or not Path(vdir).is_dir():
        raise HTTPException(404, "对照视图不存在或已过期（服务重启后旧任务会失效）")
    return Path(vdir)


@app.get("/view/{job_id}", response_class=HTMLResponse)
async def view_page(request: Request, job_id: str, user=Depends(current_user)):
    _require_legacy_job(job_id, user)
    _viewer_dir(job_id)
    job = jobs.get(job_id)
    name = Path(job["filename"]).name if job else "对照"
    return templates.TemplateResponse(request, "viewer.html", {"job_id": job_id, "filename": name})


@app.get("/api/view/{job_id}/data")
async def view_data(job_id: str, user=Depends(current_user)):
    _require_legacy_job(job_id, user)
    p = _viewer_dir(job_id) / "data.json"
    if not p.exists():
        raise HTTPException(404, "数据不存在")
    return JSONResponse(json.loads(p.read_text(encoding="utf-8")))


@app.get("/api/view/{job_id}/img/{name}")
async def view_img(job_id: str, name: str, user=Depends(current_user)):
    _require_legacy_job(job_id, user)
    if "/" in name or "\\" in name or ".." in name or not name.endswith(".png"):
        raise HTTPException(400, "非法文件名")
    p = _viewer_dir(job_id) / name
    if not p.exists():
        raise HTTPException(404, "图片不存在")
    return FileResponse(p)


# ---- 可重排双语阅读器 ----
def _reader_dir(job_id: str) -> Path:
    rdir = jobs.output_path(job_id, "reader")
    if not rdir or not Path(rdir).is_dir():
        raise HTTPException(404, "阅读视图不存在或已过期（服务重启后旧任务会失效）")
    return Path(rdir)


@app.get("/read/{job_id}", response_class=HTMLResponse)
async def read_page(request: Request, job_id: str, user=Depends(current_user)):
    _require_legacy_job(job_id, user)
    _reader_dir(job_id)
    job = jobs.get(job_id)
    name = Path(job["filename"]).name if job else "对照"
    return templates.TemplateResponse(request, "reader.html", {"job_id": job_id, "filename": name})


@app.get("/api/read/{job_id}/data")
async def read_data(job_id: str, user=Depends(current_user)):
    _require_legacy_job(job_id, user)
    p = _reader_dir(job_id) / "reader.json"
    if not p.exists():
        raise HTTPException(404, "数据不存在")
    return JSONResponse(json.loads(p.read_text(encoding="utf-8")))


@app.get("/api/read/{job_id}/img/{name}")
async def read_img(job_id: str, name: str, user=Depends(current_user)):
    _require_legacy_job(job_id, user)
    if "/" in name or "\\" in name or ".." in name or not name.endswith(".png"):
        raise HTTPException(400, "非法文件名")
    p = _reader_dir(job_id) / name
    if not p.exists():
        raise HTTPException(404, "图片不存在")
    return FileResponse(p)


def _require_legacy_job(job_id: str, user):
    job = jobs.get(job_id)
    if not job or (job.get("owner_id") != user.id and not user.is_admin):
        raise HTTPException(404, "任务不存在")
    return job


# ===================== 管理员：配置 =====================
def _masked(cfg: dict) -> dict:
    out = dict(cfg)
    out["api_key"] = MASK if cfg.get("api_key") else ""
    out["ocr_api_key"] = MASK if cfg.get("ocr_api_key") else ""
    out["model_status"] = _model_status(cfg)
    out["ocr_status_view"] = _ocr_status(cfg)
    out["bbox_status_view"] = _bbox_status(cfg)
    out["model_profiles"] = public_profiles(cfg)
    return out


def _resolve(body: dict) -> dict:
    """用表单值覆盖已存配置；api_key 为空/掩码则沿用已存值。"""
    cfg = config_store.get()
    for k in (
        "base_url", "model", "vision_model", "temperature", "json_mode", "use_mock",
        "ocr_backend", "ocr_base_url", "ocr_model", "bbox_backend",
    ):
        if k in body and body[k] is not None:
            cfg[k] = body[k]
    cfg["base_url"] = _normalize_base_url(cfg.get("base_url", ""))
    cfg["ocr_base_url"] = _normalize_base_url(cfg.get("ocr_base_url", ""))
    ak = body.get("api_key")
    if ak and ak != MASK:
        cfg["api_key"] = ak
    ocr_ak = body.get("ocr_api_key")
    if ocr_ak and ocr_ak != MASK:
        cfg["ocr_api_key"] = ocr_ak
    incoming_profiles = body.get("model_profiles")
    if isinstance(incoming_profiles, dict):
        current_profiles = cfg.get("model_profiles") or {}
        merged = {}
        for role, old in current_profiles.items():
            patch = incoming_profiles.get(role) if isinstance(incoming_profiles.get(role), dict) else {}
            item = {**old, **patch}
            if not patch.get("api_key") or patch.get("api_key") == MASK:
                item["api_key"] = old.get("api_key", "")
            if item.get("base_url"):
                # MinerU is a REST parser service. Other profiles are OpenAI-compatible.
                item["base_url"] = (item["base_url"].strip().rstrip("/") if role == "mineru_api"
                                    else _normalize_base_url(item["base_url"]))
            merged[role] = item
        cfg["model_profiles"] = merged
    return cfg


def _normalize_base_url(base_url: str) -> str:
    value = (base_url or "").strip().rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme in {"http", "https"} and parsed.netloc and not parsed.path:
        return f"{value}/v1"
    return value


def _validate_base_url(base_url: str) -> None:
    parsed = urlparse(_normalize_base_url(base_url))
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise HTTPException(400, "请填写有效的模型网关地址，例如 http://10.0.0.5:80/v1")


def _validate_for_models(cfg: dict) -> None:
    _validate_base_url(cfg.get("base_url", ""))


def _validate_for_test(cfg: dict) -> None:
    if cfg.get("use_mock"):
        return
    _validate_base_url(cfg.get("base_url", ""))
    if not (cfg.get("model") or "").strip():
        raise HTTPException(400, "请先选择或填写文本模型。")


def _validate_for_ocr_test(cfg: dict) -> None:
    if cfg.get("use_mock"):
        return
    if cfg.get("ocr_backend") == "unlimited":
        _validate_base_url(cfg.get("ocr_base_url", ""))
        if not (cfg.get("ocr_model") or "").strip():
            raise HTTPException(400, "请填写 OCR 模型名，例如 Unlimited-OCR。")
        return
    if not (cfg.get("vision_model") or "").strip():
        raise HTTPException(400, "当前 OCR 后端为通用视觉模型，请先选择视觉模型，或切换到 Unlimited-OCR。")


def _validate_for_bbox_test(cfg: dict) -> None:
    if cfg.get("bbox_backend") == "none":
        raise HTTPException(400, "文本位置检测已关闭，请先选择 PaddleOCR。")
    if cfg.get("bbox_backend") != "paddleocr":
        raise HTTPException(400, "未知的文本位置检测后端。")


def _same_connection_inputs(a: dict, b: dict) -> bool:
    keys = ("base_url", "api_key", "model", "temperature", "json_mode", "use_mock")
    return all(a.get(k) == b.get(k) for k in keys)


def _same_gateway_inputs(a: dict, b: dict) -> bool:
    keys = ("base_url", "api_key", "use_mock")
    return all(a.get(k) == b.get(k) for k in keys)


def _same_ocr_inputs(a: dict, b: dict) -> bool:
    keys = ("ocr_backend", "ocr_base_url", "ocr_api_key", "ocr_model", "vision_model", "use_mock")
    return all(a.get(k) == b.get(k) for k in keys)


def _same_bbox_inputs(a: dict, b: dict) -> bool:
    return a.get("bbox_backend") == b.get("bbox_backend")


def _ocr_status(cfg: dict) -> dict:
    if cfg.get("ocr_backend") != "unlimited":
        if cfg.get("vision_model") or cfg.get("use_mock"):
            return {"key": "vision", "label": "通用视觉", "class": "unverified", "detail": "使用视觉模型读图"}
        return {"key": "missing", "label": "未配置", "class": "missing", "detail": "未配置视觉模型或 OCR 服务"}
    if not (cfg.get("ocr_base_url") or "").strip() or not (cfg.get("ocr_model") or "").strip():
        return {"key": "missing", "label": "未配置", "class": "missing", "detail": "缺少 OCR 地址或模型名"}
    status = cfg.get("ocr_status") or "unverified"
    if status == "connected":
        return {"key": "connected", "label": "OCR 已连接", "class": "connected", "detail": "最近一次 OCR 测试成功"}
    if status == "failed":
        return {
            "key": "failed",
            "label": "OCR 失败",
            "class": "failed",
            "detail": cfg.get("ocr_error") or "最近一次 OCR 测试失败",
        }
    return {"key": "unverified", "label": "OCR 未验证", "class": "unverified", "detail": "保存后尚未测试 OCR"}


def _bbox_status(cfg: dict) -> dict:
    if cfg.get("bbox_backend") != "paddleocr":
        return {"key": "off", "label": "位置检测关闭", "class": "unverified", "detail": "OCR 行坐标使用估算位置"}
    status = cfg.get("bbox_status") or "unverified"
    if status == "connected":
        return {"key": "connected", "label": "位置检测已连接", "class": "connected", "detail": "最近一次 BBox 检测成功"}
    if status == "failed":
        return {
            "key": "failed",
            "label": "位置检测失败",
            "class": "failed",
            "detail": cfg.get("bbox_error") or "最近一次 BBox 检测失败",
        }
    return {"key": "unverified", "label": "位置检测未验证", "class": "unverified", "detail": "保存后尚未测试 BBox 检测"}


def _sample_ocr_png() -> bytes:
    import fitz

    doc = fitz.open()
    try:
        page = doc.new_page(width=420, height=160)
        page.insert_text((36, 78), "OCR TEST\nPump station inlet", fontsize=24, color=(0, 0, 0))
        return page.get_pixmap(matrix=fitz.Matrix(2, 2)).tobytes("png")
    finally:
        doc.close()


@app.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request, admin=Depends(current_admin)):
    return templates.TemplateResponse(
        request, "admin.html",
        {"user_id": admin.id, "user": admin, **_page_ctx("admin")},
    )


@app.get("/api/admin/config", dependencies=[Depends(current_admin)])
async def admin_get_config():
    return _masked(config_store.get())


@app.post("/api/admin/config", dependencies=[Depends(current_admin)])
async def admin_save_config(body: dict):
    saved = config_store.save(_resolve(body))
    return _masked(saved)


@app.post("/api/admin/models", dependencies=[Depends(current_admin)])
async def admin_list_models(body: dict):
    cfg = _resolve(body)
    try:
        _validate_for_models(cfg)
        return {"models": await llm.list_models(cfg), "config": _masked(cfg)}
    except Exception as err:  # noqa: BLE001
        if isinstance(err, HTTPException):
            raise err
        if _same_gateway_inputs(config_store.get(), cfg):
            config_store.mark_connection("failed", str(err))
        raise HTTPException(502, f"获取模型列表失败：{err}")


@app.post("/api/admin/test", dependencies=[Depends(current_admin)])
async def admin_test(body: dict):
    cfg = _resolve(body)
    try:
        _validate_for_test(cfg)
        out = await llm.translate_text("Centrifugal pump and control valve.", cfg=cfg)
        if cfg.get("use_mock"):
            config_store.save(cfg)
            saved = config_store.mark_connection("mock")
        else:
            config_store.save(cfg)
            saved = config_store.mark_connection("connected")
        return {"ok": True, "sample": out, "config": _masked(saved)}
    except Exception as err:  # noqa: BLE001
        msg = err.detail if isinstance(err, HTTPException) else str(err)
        if not cfg.get("use_mock"):
            current = config_store.get()
            if _same_connection_inputs(current, cfg):
                saved = config_store.mark_connection("failed", msg)
            else:
                saved = {**cfg, "connection_status": "failed", "connection_error": msg, "connected_at": ""}
            return {"ok": False, "error": msg, "config": _masked(saved)}
        return {"ok": False, "error": msg, "config": _masked(config_store.get())}


@app.post("/api/admin/test-ocr", dependencies=[Depends(current_admin)])
async def admin_test_ocr(body: dict):
    cfg = _resolve(body)
    try:
        _validate_for_ocr_test(cfg)
        text = (await llm.ocr_extract(_sample_ocr_png(), cfg)).strip()
        if not text:
            raise RuntimeError("OCR 服务返回为空，未识别出测试图片中的英文。")
        config_store.save(cfg)
        saved = config_store.mark_ocr("connected")
        return {"ok": True, "sample": text[:500], "config": _masked(saved)}
    except Exception as err:  # noqa: BLE001
        msg = err.detail if isinstance(err, HTTPException) else str(err)
        current = config_store.get()
        if _same_ocr_inputs(current, cfg):
            saved = config_store.mark_ocr("failed", msg)
        else:
            saved = {**cfg, "ocr_status": "failed", "ocr_error": msg}
        return {"ok": False, "error": msg, "config": _masked(saved)}


@app.post("/api/admin/test-bbox", dependencies=[Depends(current_admin)])
async def admin_test_bbox(body: dict):
    cfg = _resolve(body)
    try:
        _validate_for_bbox_test(cfg)
        sample = _sample_ocr_png()
        boxes = await asyncio.to_thread(
            detect_text_boxes,
            sample,
            {"page": 0, "x": 0, "y": 0, "w": 420, "h": 160},
            cfg,
        )
        if not boxes:
            raise RuntimeError("未检测到文本框，请确认 PaddleOCR 安装正常。")
        config_store.save(cfg)
        saved = config_store.mark_bbox("connected")
        return {"ok": True, "count": len(boxes), "config": _masked(saved)}
    except Exception as err:  # noqa: BLE001
        msg = err.detail if isinstance(err, HTTPException) else str(err)
        if cfg.get("bbox_backend") != "paddleocr":
            saved = config_store.save({**cfg, "bbox_status": "unverified", "bbox_error": ""})
            return {"ok": False, "error": msg, "config": _masked(saved)}
        current = config_store.get()
        if _same_bbox_inputs(current, cfg):
            saved = config_store.mark_bbox("failed", msg)
        else:
            saved = {**cfg, "bbox_status": "failed", "bbox_error": msg}
        return {"ok": False, "error": msg, "config": _masked(saved)}


@app.post("/api/admin/profile-test/{role}", dependencies=[Depends(current_admin)])
async def admin_test_profile(role: str, body: dict):
    cfg = _resolve(body)
    profile = (cfg.get("model_profiles") or {}).get(role)
    if not profile:
        raise HTTPException(404, "未知模型角色")
    if not profile.get("enabled"):
        raise HTTPException(400, "该模型角色尚未启用")
    try:
        if role in {"mineru_api", "mineru_vlm"}:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pdf = _sample_capability_pdf(root / "capability.pdf")
                ir = await parse_document(pdf, root / "result", "capability-test", cfg)
                kinds = sorted({b.type for b in ir.blocks})
                if not ir.blocks:
                    raise RuntimeError("MinerU真实解析返回空文档")
                sample = f"真实解析成功：{ir.page_count}页、{len(ir.blocks)}块，类型 {','.join(kinds)}"
        elif role == "paddle_ocr_vl":
            cfg["model_profiles"][role] = profile
            results = {task: await paddle_region(_sample_ocr_png(), task, cfg)
                       for task in ("ocr", "table", "chart", "spotting")}
            missing = [task for task, result in results.items() if not result.get("raw")]
            if missing:
                raise RuntimeError("以下真实能力返回为空：" + ",".join(missing))
            sample = "真实区域任务成功：ocr/table/chart/spotting"
        elif role == "unlimited_ocr":
            cfg["model_profiles"][role] = profile
            one = await unlimited_pages([_sample_ocr_png()], cfg)
            two = await unlimited_pages([_sample_ocr_png(), _sample_ocr_png()], cfg)
            if not one.get("text") or not two.get("text"):
                raise RuntimeError("单页gundam或双页base真实解析返回为空")
            sample = "真实解析成功：单页gundam + 双页base"
        elif role == "vision_review_model":
            cfg["model_profiles"][role] = profile
            result = await vision_review(_sample_ocr_png(), {"labels": [{"text": "Pressure", "bbox": [0, 0, 1, 1]}]}, cfg)
            if not result.get("summary"):
                raise RuntimeError("视觉复核未返回结构化说明")
            sample = result["summary"][:500]
        elif role == "translation_model":
            domain_raw = await llm.structured_json(
                "你是化工工程专业识别器，只输出严格 JSON。",
                "识别样例 control valve datasheet 的行业、专业、文档类型、子领域、置信度、证据和提示画像。",
                cfg=cfg, role="translation_model",
            )
            DomainProfile.from_dict(domain_raw)
            terms_raw = await llm.structured_json(
                "你是化工工程术语规划器，只输出严格 JSON。",
                "为 control valve 制定含 source、target、category、confidence、protected、ambiguous 的 terms 数组。",
                cfg=cfg, role="translation_model",
            )
            required_term_fields = {
                "source", "target", "category", "confidence", "protected", "ambiguous",
            }
            raw_terms = terms_raw.get("terms") if isinstance(terms_raw, dict) else None
            if not isinstance(raw_terms, list):
                raise RuntimeError("术语计划缺少 terms 数组")
            for index, raw_term in enumerate(raw_terms):
                if not isinstance(raw_term, dict):
                    raise RuntimeError(f"术语计划第 {index + 1} 项不是 JSON 对象")
                missing = sorted(required_term_fields - raw_term.keys())
                if missing:
                    raise RuntimeError(
                        f"术语计划第 {index + 1} 项缺少必需字段：{','.join(missing)}"
                    )
            plan = TaskTermPlan.from_dict(terms_raw)
            if not plan.terms:
                raise RuntimeError("术语计划未返回术语")
            expected = {"cap-001", "cap-009"}
            pairs = await llm.translate_engineering_batch({
                "cap-001": "control valve",
                "cap-009": "design pressure 2.5 MPa",
            }, cfg=cfg)
            keys = [key for key, value in pairs if isinstance(key, str) and isinstance(value, str) and value.strip()]
            if len(keys) != len(expected) or len(set(keys)) != len(keys) or set(keys) != expected:
                raise RuntimeError("结构化翻译 ID 被修改、遗漏、增加、重复或译文为空")
            sample = "专业识别 JSON、术语计划 JSON、稳定 ID 结构化翻译均通过"
        else:
            from openai import AsyncOpenAI
            client = AsyncOpenAI(base_url=profile["base_url"], api_key=profile.get("api_key") or "EMPTY", timeout=30)
            r = await client.chat.completions.create(
                model=profile["model"], temperature=0,
                messages=[{"role": "user", "content": '将以下JSON值英译中，键必须原样返回，只输出JSON：{"blk-001":"control valve","blk-009":"design pressure 2.5 MPa"}'}],
            )
            raw = (r.choices[0].message.content or "").strip()
            if "blk-001" not in raw or "blk-009" not in raw:
                raise RuntimeError("结构化ID未原样返回")
            sample = raw[:500]
        return {"ok": True, "sample": sample, "config": _masked(cfg)}
    except Exception as err:
        return {"ok": False, "error": str(err), "config": _masked(cfg)}


def _sample_capability_pdf(path: Path) -> Path:
    import fitz
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((50, 70), "Process Design Basis", fontsize=16)
    page.insert_textbox(fitz.Rect(50, 90, 540, 155), "The control valve design pressure is 2.5 MPa.", fontsize=11)
    for x in (50, 210, 370, 540):
        page.draw_line((x, 190), (x, 260))
    for y in (190, 225, 260):
        page.draw_line((50, y), (540, y))
    page.insert_text((60, 215), "Tag")
    page.insert_text((220, 215), "Service")
    page.insert_text((380, 215), "Pressure")
    page.insert_image(fitz.Rect(50, 300, 470, 460), stream=_sample_ocr_png())
    doc.save(path)
    doc.close()
    return path
