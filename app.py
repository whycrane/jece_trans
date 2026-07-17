"""FastAPI 入口：
- 普通用户：Excel / 文档 上传 -> 后台异步翻译 -> 进度查询 -> 下载（无需登录）。
- 管理员：LDAP 登录且具备管理员权限后，在 /admin 配置大模型（base_url/api_key/model/mock 等），运行时生效。
"""
from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

import config_store
import jobs
from config import BASE_DIR, OUTPUT_DIR, UPLOAD_DIR, settings
from core.doc_translator import SUPPORTED as DOC_EXTS
from core.doc_translator import translate_document
from core.excel_translator import translate_excel
from core.bbox_client import detect_text_boxes
from core.llm_client import llm
from core.model_profiles import get_profile, public_profiles
from core.service_capability_tests import profile_role, run_capability
from auth import AuthenticationRequired, current_admin, current_user
from database import get_db, init_db
from models import TaskRecord
from sqlalchemy import select
from sqlalchemy.orm import Session
from task_queue import create_task, enqueue
from worker import run_production_acceptance_async
from document_api import router as document_router, workflow_for_request
from engineering_excel_api import (
    cleanup_engineering_trash,
    cleanup_expired_engineering_excel,
    router as engineering_excel_router,
)
from legacy_cleanup import cleanup_legacy_jobs
from upload_limit import UploadBodyLimitMiddleware

MASK = "********"
_MINERU_HTTP_BACKENDS = {"hybrid-http-client", "vlm-http-client"}

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    await asyncio.to_thread(init_db)
    cleanup_task = asyncio.create_task(_cleanup_loop())
    _bg_tasks.add(cleanup_task)
    try:
        yield
    finally:
        cleanup_task.cancel()
        await asyncio.gather(cleanup_task, return_exceptions=True)
        _bg_tasks.discard(cleanup_task)
        close = getattr(llm, "aclose", None)
        if close is not None:
            result = close()
            if hasattr(result, "__await__"):
                await result


app = FastAPI(title="PID 翻译工具", lifespan=_lifespan)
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
    if not (file.filename or "").lower().endswith(".xlsx"):
        raise HTTPException(400, "请上传 .xlsx 文件；暂不支持 XLSM")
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
    if ext == ".pdf" and workflow_for_request(
        config_store.get(), user.id, "pdf", is_admin=bool(user.is_admin),
        username=str(user.username or ""),
    ) == "four_model":
        raise HTTPException(409, "PDF 请从文档库上传，以确保使用持久任务和生产质量门禁")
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
    out["service_statuses"] = {
        role: config_store.service_test_view(role, get_profile(role, cfg))
        for role in (
            "translation_model", "general_vision_model", "mineru_api",
            "paddle_ocr_vl", "unlimited_ocr",
        )
    }
    out.pop("service_test_results", None)
    out["production_acceptance"] = config_store.acceptance_view(cfg)
    return out


def _resolve(body: dict) -> dict:
    """用表单值覆盖已存配置；api_key 为空/掩码则沿用已存值。"""
    cfg = config_store.get()
    for k in (
        "base_url", "model", "vision_model", "temperature", "json_mode", "use_mock",
        "enable_document_context",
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
                item["base_url"] = _normalize_profile_url(role, item["base_url"])
            merged[role] = item
        cfg["model_profiles"] = merged
    incoming_workflow = body.get("four_model_workflow")
    if isinstance(incoming_workflow, dict):
        workflow = dict(cfg.get("four_model_workflow") or {})
        for key in (
            "canary_user_ids", "canary_document_kinds", "mineru_effort",
            "unlimited_char_budget", "unlimited_max_pages", "render_dpi",
            "paddle_enhancement", "qwen_adjudication", "restricted_recovery",
        ):
            if key in incoming_workflow:
                workflow[key] = incoming_workflow[key]
        cfg["four_model_workflow"] = workflow
    resolved = config_store.normalize_runtime(cfg)
    _validate_mineru_runtime_config(resolved)
    return resolved


def _validate_mineru_runtime_config(cfg: dict) -> None:
    profiles = cfg.get("model_profiles") or {}
    mineru = profiles.get("mineru_api") or {}
    vlm = profiles.get("mineru_vlm") or {}
    backend = mineru.get("backend", "service-default")
    if backend in _MINERU_HTTP_BACKENDS and not str(vlm.get("base_url") or "").strip():
        raise ValueError("MinerU 选择 HTTP 客户端后端时必须填写模型服务地址（server_url）")


def _normalize_profile_url(role: str, base_url: str) -> str:
    value = (base_url or "").strip().rstrip("/")
    if role in {"mineru_api", "paddle_ocr_vl"}:
        return value
    return _normalize_base_url(value)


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
    try:
        saved = config_store.save(_resolve(body))
    except ValueError as err:
        raise HTTPException(409, str(err)) from err
    return _masked(saved)


@app.post("/api/admin/production-acceptance")
async def start_production_acceptance(
    background: BackgroundTasks, admin=Depends(current_admin), db: Session = Depends(get_db),
):
    existing = db.scalar(select(TaskRecord).where(
        TaskRecord.kind == "production_acceptance",
        TaskRecord.status.in_(("queued", "running")),
    ).order_by(TaskRecord.created_at.desc()))
    if existing:
        return {"task_id": existing.id, "reused": True}
    task = create_task(db, kind="production_acceptance", user_id=admin.id)
    db.commit()
    try:
        mode = enqueue(task.id, "worker.run_production_acceptance")
    except Exception as err:
        task.status, task.stage, task.error = "error", "入队失败", "自动验收任务队列暂时不可用"
        db.commit()
        raise HTTPException(503, task.error) from err
    if mode == "inline":
        background.add_task(run_production_acceptance_async, task.id)
    return {"task_id": task.id, "reused": False}


@app.post("/api/admin/workflow-activation")
async def activate_workflow(body: dict, admin=Depends(current_admin)):
    mode = str(body.get("mode") or "off")
    if mode not in {"off", "admin", "canary", "on"}:
        raise HTTPException(400, "四模型工作流模式无效")
    try:
        cfg = config_store.set_workflow_mode(mode)
    except ValueError as err:
        raise HTTPException(409, str(err)) from err
    return {
        "workflow": cfg["four_model_workflow"],
        "production_acceptance": config_store.acceptance_view(cfg),
    }


@app.post("/api/admin/component-rollback")
async def rollback_workflow_component(body: dict, admin=Depends(current_admin)):
    try:
        cfg = config_store.rollback_component(str(body.get("version_id") or ""))
    except ValueError as err:
        raise HTTPException(409, str(err)) from err
    return {
        "workflow": cfg["four_model_workflow"],
        "production_acceptance": config_store.acceptance_view(cfg),
        "requires_acceptance": True,
    }


@app.post(
    "/api/admin/service-test/{service}/{capability}",
    dependencies=[Depends(current_admin)],
)
async def admin_service_test(service: str, capability: str, body: dict):
    return await _service_test_response(service, capability, body)


async def _service_test_response(service: str, capability: str, body: dict) -> dict:
    try:
        role = profile_role(service, capability)
    except ValueError as err:
        raise HTTPException(404, str(err)) from err
    cfg = _resolve(body)
    result = await run_capability(service, capability, cfg, client=llm)
    profile = get_profile(role, cfg)
    config_store.record_service_test(
        role,
        capability,
        profile,
        {
            "status": result.status,
            "latency_ms": result.latency_ms,
            "tested_at": result.tested_at,
            "error": result.error,
        },
    )
    return {**result.to_public(), "config": _masked(cfg)}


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
    result = await _service_test_response("openai", "translation", body)
    return _compat_test_response(result)


@app.post("/api/admin/test-ocr", dependencies=[Depends(current_admin)])
async def admin_test_ocr(body: dict):
    cfg = _resolve(body)
    unlimited = get_profile("unlimited_ocr", cfg)
    pair = ("unlimited-ocr", "single") if unlimited.get("enabled") else ("openai", "vision")
    result = await _service_test_response(pair[0], pair[1], body)
    return _compat_test_response(result)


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


_PROFILE_TEST_MAPPING = {
    "translation_model": [("openai", "translation")],
    "engineering_context_model": [("openai", "translation")],
    "text_review_model": [("openai", "translation")],
    "general_vision_model": [("openai", "vision")],
    "vision_review_model": [("openai", "vision")],
    "mineru_api": [("mineru", "health"), ("mineru", "parse")],
    "mineru_vlm": [("mineru", "health"), ("mineru", "parse")],
    "paddle_ocr_vl": [("paddleocr-vl", "layout")],
    "unlimited_ocr": [("unlimited-ocr", "single"), ("unlimited-ocr", "multi")],
}


def _profile_test_pairs(role: str, cfg: dict) -> list[tuple[str, str]]:
    pairs = _PROFILE_TEST_MAPPING.get(role)
    if pairs is None:
        return []
    if role in {"mineru_api", "mineru_vlm"}:
        backend = str(
            get_profile("mineru_api", cfg).get("backend") or "service-default"
        ).strip()
        if backend == "service-default":
            return [("mineru", "parse")]
    return list(pairs)


@app.post("/api/admin/profile-test/{role}", dependencies=[Depends(current_admin)])
async def admin_test_profile(role: str, body: dict):
    if role not in _PROFILE_TEST_MAPPING:
        raise HTTPException(404, "未知模型角色")
    cfg = _resolve(body)
    pairs = _profile_test_pairs(role, cfg)
    results = [await _service_test_response(service, capability, body)
               for service, capability in pairs]
    ok = all(result.get("ok") for result in results)
    return {
        "ok": ok,
        "sample": "；".join(str(result.get("summary") or "") for result in results if result.get("summary")),
        "error": "；".join(str(result.get("error") or "") for result in results if result.get("error")),
        "config": results[-1]["config"],
    }


def _compat_test_response(result: dict) -> dict:
    return {
        "ok": bool(result.get("ok")),
        "sample": str(result.get("summary") or ""),
        "error": str(result.get("error") or ""),
        "config": result.get("config") or {},
    }
