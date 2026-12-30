from __future__ import annotations

import os
import secrets
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Query, Request
from fastapi import Path as ApiPath
from fastapi.openapi.utils import get_openapi
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.app_logging import get_logger, setup_logging
from src.app_paths import __version__, ensure_user_dirs
from src.bilibili_auth import resolve_effective_uid
from src.bilibili_login import QR_IMAGE_PATH
from src.job_store import job_attention, list_recent_jobs
from src.log_redact import redact_obj
from src.llm_client import test_llm_connection
from src.llm_settings import (
    build_llm_config_from_inputs,
    get_llm_settings_public,
    load_llm_values,
    mark_llm_test_passed,
    save_llm_settings,
)
from src.sources.common import is_valid_dynamic_id, load_previous_output
from src.state_store import get_watch_last_synced_at
from src.writer_lock import writer_lock, WriterLockBusy
from src.db.uids import GLOBAL_SETTINGS_UID
from src.user_settings import (
    DEFAULT_PARTICIPATE_FALLBACK_TEXT,
    DEFAULT_PARTICIPATE_TEXT,
    DEFAULT_PARTICIPATE_TEXT_MODE,
    get_participate_settings_for_uid,
    update_participate_settings_for_uid,
)
from src.watch_sync import MAX_WINDOW_SECONDS, OUTPUT_PATH as WATCH_OUTPUT_PATH, compute_sync_window
from src.watch_users import add_watch_user, get_watch_users_payload, remove_watch_user
from web.account_service import ack_at_unread_notice, browser_id, clear_login_cookie, get_account_extras, get_account_profile
from web.activity_service import (
    ACTIVITY_PAGE_SIZE,
    get_summary,
    list_activities,
    summarize_triple_participate_targets,
)
from web.api_errors import (
    AppError,
    ErrorCode,
    patch_openapi_schema,
    register_exception_handlers,
    require_llm_ready,
    require_login,
    require_matching_uid,
)
from web.auto_scheduler import auto_scheduler
from web.backups import router as backups_router
from web.job_runner import runner
from web.product_routes import install_product_routes
from web.schemas import (
    ALLOWED_JOB_ACTIONS,
    AccountSwitchRequest,
    AckAtUnreadRequest,
    AutoStartRequest,
    DiagnosticsBundleOut,
    DiagnosticsLogsOut,
    JobRequest,
    JobStartOut,
    JobStatusOut,
    LlmSettingsRequest,
    OkResponse,
    ParticipateTextRequest,
    UpdatesCheckOut,
    WatchUserRequest,
)
from web.schemas.jobs import JobSubmissionOut, validate_job_params

ensure_user_dirs()
setup_logging(console=False)
logger = get_logger("api")
try:
    from src.config_health import log_config_health

    log_config_health()
except Exception:
    logger.exception("配置自检失败（已忽略，不阻断启动）")
runner.recover_on_startup()

WEB_DIR = Path(__file__).resolve().parent
STATIC_DIR = WEB_DIR / "static"
DIST_DIR = STATIC_DIR / "dist"


def _reject_mutation_while_job_running(request: Request) -> Iterator[None]:
    """默认保护所有写入口。任务启动由 JobRunner 自己取得同一把锁。"""
    path = request.url.path
    if request.method in {"GET", "HEAD", "OPTIONS"} or path in {"/api/jobs/cancel", "/api/auto/stop"}:
        yield
        return
    if runner.is_running():
        raise AppError(ErrorCode.JOB_BUSY, "已有任务正在运行，请等任务结束后再操作")
    if path in {"/api/jobs", "/api/auto/start"}:
        yield
        return
    try:
        with writer_lock(owner="web:mutation"):
            yield
    except WriterLockBusy as exc:
        raise AppError(ErrorCode.JOB_BUSY, "已有写入操作正在进行，请稍后再试") from exc


app = FastAPI(
    dependencies=[Depends(_reject_mutation_while_job_running)],
    title="Binggo 本地控制台 API",
    version=__version__,
    description="Binggo 本机控制台 API。失败响应统一为 ErrorBody（error.code / error.message / detail）。",
)
class AssetCacheMiddleware:
    """为 hashed /assets/* 加长缓存；纯 ASGI，不缓冲 body。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not str(scope.get("path") or "").startswith("/assets/"):
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "public, max-age=31536000, immutable"
            await send(message)

        await self.app(scope, receive, send_wrapper)


# 纯 ASGI 中间件：勿用 BaseHTTPMiddleware，以免缓冲/打断 SSE
app.add_middleware(AssetCacheMiddleware)
# localhost 控制面防护（Host/DNS rebinding + 跨站 mutation Origin 校验）
from web.local_guard import LocalControlPlaneGuard

app.add_middleware(LocalControlPlaneGuard)
register_exception_handlers(app)
app.include_router(backups_router)
install_product_routes(app)

_JOB_REQUIRES_LOGIN = frozenset(
    {
        "participate",
        "participate_triple",
        "refresh_all",
        "refresh_source",
        "refresh_status",
        "refresh_watch",
        "check_prize",
        "clear_follows",
    }
)
_JOB_REQUIRES_LLM = frozenset(
    {
        "participate",
        "participate_triple",
        "refresh_all",
        "refresh_source",
        "refresh_watch",
    }
)


def validate_job_prerequisites(action: str, account: dict[str, Any] | None = None) -> None:
    """统一任务前置政策：/api/jobs 端点与 AutoScheduler 共用。

    action 需要登录但 account 未登录 → AppError(AUTH_REQUIRED)；
    action 需要 LLM 就绪但未就绪 → AppError(LLM_NOT_READY)。
    account 为 get_account_profile() 的返回值；为 None 时按未登录处理，
    由调用方（后台线程）决定跳过策略。
    """
    if action in _JOB_REQUIRES_LOGIN:
        require_login(account or {}, message="请先扫码登录后再执行此操作")
    if action in _JOB_REQUIRES_LLM:
        require_llm_ready()


def custom_openapi() -> dict[str, Any]:
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
    )
    app.openapi_schema = patch_openapi_schema(schema)
    return app.openapi_schema


app.openapi = custom_openapi  # type: ignore[method-assign]


@app.get("/api/watch-users", tags=["stable"])
def api_watch_users() -> dict[str, Any]:
    payload = get_watch_users_payload(ensure_seeded=False)
    for user in payload["users"]:
        user["mid"] = browser_id(user["mid"])
    now = int(time.time())
    last_synced_at = get_watch_last_synced_at()
    window_start, window_end = compute_sync_window(now=now, last_synced_at=last_synced_at)
    payload["last_synced_at"] = last_synced_at
    payload["max_window_seconds"] = MAX_WINDOW_SECONDS
    payload["next_window"] = {"start": window_start, "end": window_end}
    watch_data = load_previous_output(WATCH_OUTPUT_PATH) or {}
    payload["last_scan_link_count"] = int(watch_data.get("link_count") or 0)
    return payload


@app.post("/api/watch-users", tags=["stable"])
def api_add_watch_user(request: WatchUserRequest) -> dict[str, Any]:
    account = get_account_profile()
    require_login(account, message="请先扫码登录后再管理监控用户")
    try:
        user = add_watch_user(mid=request.mid)
    except ValueError as exc:
        raise AppError(ErrorCode.VALIDATION_ERROR, str(exc)) from exc
    except OSError as exc:
        raise AppError(ErrorCode.INTERNAL, f"保存监控用户失败：{exc}") from exc
    name_fallback = str(request.mid) == user.name
    return {"ok": True, "user": {**user.to_dict(), "mid": browser_id(user.mid)}, "name_fallback": name_fallback}


@app.delete("/api/watch-users/{mid}", tags=["stable"])
def api_remove_watch_user(mid: int) -> OkResponse:
    account = get_account_profile()
    require_login(account, message="请先扫码登录后再管理监控用户")
    if mid <= 0:
        raise AppError(ErrorCode.VALIDATION_ERROR, "MID 无效")
    try:
        removed = remove_watch_user(mid=mid)
    except OSError as exc:
        raise AppError(ErrorCode.INTERNAL, f"删除监控用户失败：{exc}") from exc
    if not removed:
        raise AppError(ErrorCode.NOT_FOUND, "用户不在监控列表中")
    return OkResponse(ok=True)


@app.get("/api/account", tags=["stable"])
def api_account() -> dict[str, Any]:
    account = get_account_profile()
    return {**account, "mid": browser_id(account.get("mid"))}


@app.get("/api/accounts", tags=["account"])
def api_accounts() -> dict[str, Any]:
    from src.account_pool import get_active_uid, list_accounts

    # 遗留账号收养已挪到 `_bootstrap_user_data()`（SPEC §8 #14：GET 不写库）
    return {
        "ok": True,
        "accounts": [{**a, "uid": browser_id(a["uid"])} for a in list_accounts()],
        "active_uid": browser_id(get_active_uid()),
    }


@app.post("/api/accounts/switch", tags=["account"])
def api_switch_account(request: AccountSwitchRequest) -> dict[str, Any]:
    from src.account_pool import accounts_dir_has, set_active

    if not set_active(request.uid):
        import os

        if os.environ.get("BILI_COOKIE", "").strip():
            raise AppError(
                ErrorCode.VALIDATION_ERROR,
                "检测到 BILI_COOKIE 环境变量覆盖账号身份，无法切换账号（请清除环境变量后重试）",
            )
        if accounts_dir_has(request.uid):
            raise AppError(ErrorCode.VALIDATION_ERROR, "账号凭据不可用或切换失败，请检查本机配置或重新扫码")
        raise AppError(ErrorCode.NOT_FOUND, f"账号 {request.uid} 不存在")
    return {"ok": True, "active_uid": browser_id(request.uid)}


@app.delete("/api/accounts/{uid}", tags=["account"])
def api_remove_account(uid: int) -> dict[str, Any]:
    from src.account_pool import accounts_dir_has, remove_account

    try:
        removed = remove_account(uid)
    except RuntimeError as exc:
        raise AppError(ErrorCode.INTERNAL, str(exc)) from exc
    if not removed:
        if accounts_dir_has(uid):
            raise AppError(ErrorCode.INTERNAL, "未能移除全部账号文件，请检查目录权限后重试")
        raise AppError(ErrorCode.NOT_FOUND, f"账号 {uid} 不存在")
    return {"ok": True}


@app.get("/api/account/extras", tags=["stable"])
def api_account_extras() -> dict[str, Any]:
    try:
        return get_account_extras()
    except RuntimeError as exc:
        raise AppError(ErrorCode.AUTH_REQUIRED, str(exc)) from exc


@app.post("/api/account/ack-at-unread", tags=["stable"])
def api_ack_at_unread(request: AckAtUnreadRequest) -> dict[str, Any]:
    try:
        return ack_at_unread_notice(request.current)
    except RuntimeError as exc:
        raise AppError(ErrorCode.AUTH_REQUIRED, str(exc)) from exc
    except OSError as exc:
        raise AppError(ErrorCode.INTERNAL, f"保存提醒状态失败：{exc}") from exc


@app.get("/api/summary", tags=["stable"])
def api_summary() -> dict[str, Any]:
    payload = get_summary()
    payload["job"] = _job_snapshot(None)
    return payload


@app.get("/api/activities", tags=["stable"])
def api_activities(
    status: str | None = Query(default=None),
    type: str | None = Query(default=None, alias="type"),
    draw: str | None = Query(default=None),
    draw_window: str | None = Query(default=None),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    order: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=ACTIVITY_PAGE_SIZE, ge=1, le=ACTIVITY_PAGE_SIZE),
) -> dict[str, Any]:
    return list_activities(
        status=status,
        lottery_type=type,
        draw=draw,
        draw_window=draw_window,
        q=q,
        sort=sort,
        order=order,
        page=page,
        page_size=page_size,
    )


@app.get("/api/activities/triple-targets", tags=["stable"])
def api_triple_participate_targets(
    status: str | None = Query(default=None),
    type: str | None = Query(default=None, alias="type"),
    draw: str | None = Query(default=None),
    draw_window: str | None = Query(default=None),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    order: str | None = Query(default=None),
) -> dict[str, Any]:
    return summarize_triple_participate_targets(
        status=status,
        lottery_type=type,
        draw=draw,
        draw_window=draw_window,
        q=q,
        sort=sort,
        order=order,
    )


@app.post("/api/jobs", response_model=JobSubmissionOut, response_model_exclude_unset=True, tags=["stable"])
def api_start_job(request: JobRequest) -> dict[str, Any]:
    if request.action not in ALLOWED_JOB_ACTIONS:
        raise AppError(ErrorCode.UNSUPPORTED_ACTION, "暂不支持该操作")
    account = get_account_profile()
    validate_job_prerequisites(request.action, account)
    params = validate_job_params(request.action, request.params)
    if request.action == "refresh_source":
        from web.actions import DS_HANDLER_BY_ID

        source_id = str(params.get("source_id") or "").strip()
        if source_id not in DS_HANDLER_BY_ID:
            raise AppError(ErrorCode.VALIDATION_ERROR, "数据源 ID 无效")
    if request.action == "participate":
        dynamic_id = str(params.get("dynamic_id") or "").strip()
        if not is_valid_dynamic_id(dynamic_id):
            raise AppError(ErrorCode.VALIDATION_ERROR, "活动 ID 无效")
    if request.action == "participate_triple" and params.get("expected_dynamic_ids") is not None:
        ids = params["expected_dynamic_ids"]
        if len(set(ids)) != len(ids) or not all(is_valid_dynamic_id(item) for item in ids):
            raise AppError(ErrorCode.VALIDATION_ERROR, "候选活动 ID 无效或重复")
    account_uid = None if request.action == "login" else str(require_matching_uid(account, resolve_effective_uid(), request.expected_uid))
    preview_id = None
    if request.action == "clear_follows":
        if params["dry_run"]:
            if "preview_id" in params:
                raise AppError(ErrorCode.VALIDATION_ERROR, "预演时不能指定已有清单")
            preview_id = params["preview_id"] = secrets.token_hex(16)
        elif not (request.expected_uid and params.get("expected_partition") and params.get("preview_id")):
            raise AppError(ErrorCode.VALIDATION_ERROR, "请先预演，核对账号、分区和清单后再执行清理")
    job_id = runner.try_start(request.action, params, source="ui", account_uid=account_uid)
    if job_id is None:
        raise AppError(ErrorCode.JOB_BUSY, "已有任务正在运行")
    response = {"ok": True, "job": _job_snapshot(job_id)}
    if preview_id:
        response["preview_id"] = preview_id
    return response


def _job_snapshot(job_id: int | None) -> dict[str, Any]:
    job = runner.resolve_job_status(job_id) if job_id is not None else runner.get_status()
    return redact_obj(job.to_dict())


@app.post("/api/jobs/cancel", response_model=JobStartOut, tags=["stable"])
def api_cancel_job(job_id: int | None = Query(None, gt=0)) -> dict[str, Any]:
    target = job_id if job_id is not None else runner.get_status().id
    if target is None or not runner.cancel(expected_job_id=target):
        raise AppError(ErrorCode.JOB_NOT_CANCELLABLE, "指定任务已结束或不可取消")
    return {"ok": True, "job": _job_snapshot(target)}


@app.get("/api/jobs/current", response_model=JobStatusOut, tags=["stable"])
def api_current_job() -> dict[str, Any]:
    return _job_snapshot(None)


@app.get("/api/jobs/recent", tags=["stable"])
def api_recent_jobs(limit: int = Query(30, ge=1, le=50)) -> dict[str, Any]:
    keys = ("id", "action", "label", "state", "source", "account_uid", "started_at", "finished_at")
    rows = list_recent_jobs(limit)
    current = runner.get_status()
    # 只读期间无法写回终态，列表和按编号查询仍须一致。只替换同一编号。
    for i, row in enumerate(rows):
        if row["state"] == "running" and current.id == row["id"] and current.state != "running":
            rows[i] = current.to_dict()
    return {"jobs": redact_obj([
        {**{k: row[k] for k in keys}, "attention": job_attention(row["state"], row["result"])}
        for row in rows
    ])}


@app.get("/api/jobs/{job_id}", response_model=JobStatusOut, tags=["stable"])
def api_job(job_id: int = ApiPath(gt=0, le=2**63 - 1)) -> dict[str, Any]:
    snapshot = _job_snapshot(job_id)
    if not snapshot.get("action"):
        raise AppError(ErrorCode.NOT_FOUND, "任务记录不存在或已清理")
    return snapshot


@app.get("/api/runtime", tags=["stable"])
def api_runtime() -> dict[str, Any]:
    from src.config_health import run_config_health_checks

    report = run_config_health_checks()
    payload = report.to_dict()
    payload.update(ok=True, service="binggo", pid=os.getpid())
    return payload


@app.post(
    "/api/updates/check",
    response_model=UpdatesCheckOut,
    tags=["stable"],
)
def api_updates_check() -> dict[str, Any]:
    """手动检查 GitHub Releases；网络失败也返回 200 + ok=false。"""
    from src.update_check import check_for_updates

    return check_for_updates().to_dict()


@app.get(
    "/api/diagnostics/logs",
    response_model=DiagnosticsLogsOut,
    tags=["internal"],
    include_in_schema=False,
)
def api_diagnostics_logs(
    job_id: int | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=500),
) -> dict[str, Any]:
    from src.log_query import query_log_lines

    try:
        payload = query_log_lines(job_id=job_id, limit=limit)
    except ValueError as exc:
        raise AppError(ErrorCode.VALIDATION_ERROR, str(exc)) from exc
    return {
        "ok": True,
        "files": payload.get("files") or [],
        "count": int(payload.get("count") or 0),
        "lines": payload.get("lines") or [],
    }


@app.get(
    "/api/diagnostics/bundle",
    response_model=DiagnosticsBundleOut,
    tags=["internal"],
    include_in_schema=False,
)
def api_diagnostics_bundle(job_id: int | None = Query(default=None)) -> dict[str, Any]:
    from src.diagnostics import build_diagnostics_bundle

    bundle = build_diagnostics_bundle(
        job_id=job_id,
        current_job=runner.get_status().to_dict(),
        auto_status=auto_scheduler.get_status(),
    )
    return {"ok": True, "filename": bundle["filename"], "text": bundle["text"]}


@app.get("/api/events", tags=["streaming"])
def api_events():
    """SSE：job.* + auto.* 进程级事件流（协议见方向二）。"""
    from web.sse import sse_response

    return sse_response(
        job_snapshot=lambda: _job_snapshot(None),
        auto_snapshot=auto_scheduler.get_status,
    )


@app.get("/api/auto/status", tags=["stable"])
def api_auto_status() -> dict[str, Any]:
    return auto_scheduler.get_status()


@app.post("/api/auto/start", tags=["stable"])
def api_auto_start(request: AutoStartRequest | None = None) -> dict[str, Any]:
    try:
        return auto_scheduler.start(
            rotate_accounts=bool(request.rotate_accounts) if request else False
        )
    except RuntimeError as exc:
        text = str(exc)
        if "已在运行" in text:
            raise AppError(ErrorCode.AUTO_ALREADY_RUNNING, text) from exc
        raise AppError(ErrorCode.INTERNAL, text) from exc


@app.post("/api/auto/stop", tags=["stable"])
def api_auto_stop() -> dict[str, Any]:
    """只停止定时点击调度器，不会取消抽奖端正在运行的任务。"""
    return auto_scheduler.stop(reason="用户在监视面板停止")


@app.get("/api/auto/schedule", tags=["auto"])
def api_auto_schedule() -> dict[str, Any]:
    """返回接下来最近的定时计划（只读展示，供前端 auto 面板）。"""
    from web.auto_scheduler import get_upcoming_slots

    return {"ok": True, "slots": get_upcoming_slots(count=3)}


@app.get("/api/settings", tags=["stable"])
def api_settings(include_setup: bool = True) -> dict[str, Any]:
    llm = get_llm_settings_public()
    uid = resolve_effective_uid()
    payload = {
        "account_uid": str(uid) if uid else None,
        **get_participate_settings_for_uid(str(uid) if uid else GLOBAL_SETTINGS_UID),
        "default_participate_text": DEFAULT_PARTICIPATE_TEXT,
        "default_participate_fallback_text": DEFAULT_PARTICIPATE_FALLBACK_TEXT,
        "default_participate_text_mode": DEFAULT_PARTICIPATE_TEXT_MODE,
        "llm": llm,
    }
    if include_setup:
        payload["setup_complete"] = bool(get_account_profile().get("logged_in") and llm.get("ready"))
    return payload


@app.get("/api/settings/llm", tags=["stable"])
def api_get_llm_settings() -> dict[str, Any]:
    account = get_account_profile()
    llm = get_llm_settings_public()
    logged_in = bool(account.get("logged_in"))
    return {
        "llm": llm,
        "setup_complete": logged_in and bool(llm.get("ready")),
    }


def _read_settings(name: str, account_uid: str | None) -> tuple[int | None, dict[str, Any], dict[str, Any]]:
    from src.config_files import config_json_path, read_config_file

    uid = resolve_effective_uid()
    target = None if account_uid is None else require_matching_uid({}, uid, account_uid)
    try:
        current = read_config_file(name, target)
        if name == "notify.json" and current is not None:
            from src.draw_check import validate_notify_settings

            validate_notify_settings(current)
        if name == "participate_enhance.json" and target is not None and current is not None:
            from src.participate_enhance import validate_participate_enhance

            current = validate_participate_enhance(current)
        has_override = (current is not None if target is not None else
                        bool(uid and config_json_path(name, uid).exists()))
    except (ValueError, OSError) as exc:
        raise AppError(ErrorCode.INTERNAL, str(exc)) from exc
    return target, current or {}, {
        "ok": True,
        "account_uid": str(uid) if uid else None,
        "has_override": has_override,
    }


def _save_settings(name: str, uid: int | None, config: dict[str, Any]) -> None:
    from src.config_files import reset_json_cache, save_config_json

    try:
        save_config_json(name, config, uid)
    except OSError as exc:
        raise AppError(ErrorCode.INTERNAL, "配置保存失败，请检查本机目录权限") from exc
    reset_json_cache()


def _remove_account_settings(name: str, account_uid: str) -> dict[str, Any]:
    from src.config_files import config_json_path, reset_json_cache

    uid = require_matching_uid({}, resolve_effective_uid(), account_uid)
    try:
        config_json_path(name, uid).unlink(missing_ok=True)
    except OSError as exc:
        raise AppError(ErrorCode.INTERNAL, "独立配置删除失败，请检查本机目录权限") from exc
    reset_json_cache()
    return {"ok": True, "account_uid": str(uid), "has_override": False}


def _browser_enhance(config: dict[str, Any]) -> dict[str, Any]:
    return {**config, "at_users": [
        {**user, "uid": browser_id(user["uid"])} for user in config["at_users"]
    ]}


@app.get("/api/settings/enhance", tags=["settings"])
def api_get_enhance_settings(account_uid: str | None = None) -> dict[str, Any]:
    from src.participate_enhance import sanitize_participate_enhance

    _, raw, meta = _read_settings("participate_enhance.json", account_uid)
    return {**meta, "config": _browser_enhance(sanitize_participate_enhance(raw))}


@app.put("/api/settings/enhance", tags=["settings"])
def api_update_enhance_settings(request: dict[str, Any], account_uid: str | None = None) -> dict[str, Any]:
    from src.participate_enhance import validate_participate_enhance

    uid, _, meta = _read_settings("participate_enhance.json", account_uid)
    try:
        merged = validate_participate_enhance(request)
    except ValueError as exc:
        raise AppError(ErrorCode.VALIDATION_ERROR, str(exc)) from exc
    _save_settings("participate_enhance.json", uid, merged)
    return {**meta, "has_override": uid is not None or meta["has_override"], "config": _browser_enhance(merged)}


@app.delete("/api/settings/enhance", tags=["settings"])
def api_clear_enhance_override(account_uid: str) -> dict[str, Any]:
    return _remove_account_settings("participate_enhance.json", account_uid)


@app.get("/api/settings/notify", tags=["settings"])
def api_get_notify_settings(account_uid: str | None = None) -> dict[str, Any]:
    from src.config_files import sanitize_config_secrets
    from src.draw_check import DEFAULT_KEYWORDS

    _, raw, meta = _read_settings("notify.json", account_uid)
    config = sanitize_config_secrets(raw)
    if config.get("keywords") is None:
        config["keywords"] = DEFAULT_KEYWORDS
    return {**meta, "config": config}


@app.put("/api/settings/notify", tags=["settings"])
def api_update_notify_settings(request: dict[str, Any], account_uid: str | None = None) -> dict[str, Any]:
    from src.config_files import restore_config_secrets
    from src.draw_check import validate_notify_settings

    uid, saved, _ = _read_settings("notify.json", account_uid)
    try:
        validate_notify_settings(request)
        restored = restore_config_secrets(saved, request)
    except ValueError as exc:
        raise AppError(ErrorCode.VALIDATION_ERROR, str(exc)) from exc
    _save_settings("notify.json", uid, restored)
    return api_get_notify_settings(account_uid)


@app.delete("/api/settings/notify", tags=["settings"])
def api_clear_notify_override(account_uid: str) -> dict[str, Any]:
    return _remove_account_settings("notify.json", account_uid)


@app.post("/api/settings/llm/test", tags=["stable"])
def api_test_llm_settings(request: LlmSettingsRequest) -> dict[str, Any]:
    account = get_account_profile()
    require_login(account, message="请先扫码登录后再测试 LLM")
    try:
        saved = load_llm_values()
        test_key = request.api_key.strip() or saved.get("LLM_API_KEY", "").strip()
        test_base = (request.base_url or "").strip().rstrip("/")
        test_model = request.model_name.strip() or saved.get("LLM_MODEL_NAME", "").strip()
        config = build_llm_config_from_inputs(
            api_key=test_key,
            base_url=test_base,
            model_name=test_model,
        )
        endpoint = test_llm_connection(config)
        llm = mark_llm_test_passed(
            api_key=test_key,
            base_url=test_base,
            model_name=test_model,
        )
    except ValueError as exc:
        raise AppError(ErrorCode.VALIDATION_ERROR, str(exc)) from exc
    except RuntimeError as exc:
        raise AppError(ErrorCode.VALIDATION_ERROR, str(exc)) from exc
    logged_in = bool(account.get("logged_in"))
    return {
        "ok": True,
        "message": f"连接成功：{endpoint}",
        "llm": llm,
        "setup_complete": logged_in and bool(llm.get("ready")),
    }


@app.post("/api/settings/llm", tags=["stable"])
def api_update_llm_settings(request: LlmSettingsRequest) -> dict[str, Any]:
    account = get_account_profile()
    require_login(account, message="请先扫码登录后再配置 LLM")
    try:
        llm = save_llm_settings(
            api_key=request.api_key.strip() or None,
            base_url=request.base_url,
            model_name=request.model_name,
        )
    except ValueError as exc:
        raise AppError(ErrorCode.VALIDATION_ERROR, str(exc)) from exc
    except OSError as exc:
        raise AppError(ErrorCode.INTERNAL, f"保存 LLM 配置失败：{exc}") from exc
    logged_in = bool(account.get("logged_in"))
    return {
        "llm": llm,
        "setup_complete": logged_in and bool(llm.get("ready")),
    }


@app.put("/api/settings/participate-text", tags=["stable"])
def api_update_participate_text(request: ParticipateTextRequest) -> dict[str, Any]:
    account = get_account_profile()
    require_login(account, message="请先扫码登录后再修改参与文案")
    uid = str(require_matching_uid(account, resolve_effective_uid(), request.expected_uid))
    try:
        payload = update_participate_settings_for_uid(
            uid, request.model_dump(exclude_none=True, exclude={"expected_uid"})
        )
    except OSError as exc:
        raise AppError(ErrorCode.INTERNAL, f"保存参与文案失败：{exc}") from exc
    if not payload:
        raise AppError(ErrorCode.VALIDATION_ERROR, "未提供可保存的设置")
    return payload


@app.post("/api/logout", response_model=OkResponse, tags=["stable"])
def api_logout() -> dict[str, Any]:
    import os

    if os.environ.get("BILI_COOKIE", "").strip():
        # env 覆盖登录态：cookies.txt/active 的清除不影响实际身份，返回假成功会误导
        raise AppError(
            ErrorCode.VALIDATION_ERROR,
            "检测到 BILI_COOKIE 环境变量管理登录态，无法从 UI 注销（请清除环境变量后重试）",
        )
    try:
        clear_login_cookie()
    except OSError as exc:
        raise AppError(ErrorCode.INTERNAL, f"退出登录失败：{exc}") from exc
    return {"ok": True}


@app.get("/api/login/qrcode", tags=["stable"])
def api_login_qrcode(job_id: int | None = Query(None, gt=0)) -> Response:
    status = runner.get_status()
    if (status.action != "login" or status.state != "running" or
            (job_id is not None and status.id != job_id) or
            not (status.result or {}).get("qrcode_refreshed_at")):
        raise AppError(ErrorCode.NOT_FOUND, "二维码尚未生成")
    try:
        image = QR_IMAGE_PATH.read_bytes()
    except OSError as exc:
        raise AppError(ErrorCode.NOT_FOUND, "二维码尚未生成") from exc
    current = runner.get_status()
    if current.id != status.id or current.state != "running":
        raise AppError(ErrorCode.NOT_FOUND, "扫码登录已结束")
    return Response(
        image,
        media_type="image/png",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
        },
    )


@app.get("/favicon.svg", tags=["internal"], include_in_schema=False)
def api_favicon() -> FileResponse:
    favicon = DIST_DIR / "favicon.svg"
    if not favicon.exists():
        favicon = STATIC_DIR / "favicon.svg"
    if not favicon.exists():
        raise AppError(ErrorCode.NOT_FOUND, "favicon 不存在")
    return FileResponse(favicon, media_type="image/svg+xml")


if not (DIST_DIR / "index.html").exists():
    logger.error(
        "未找到 web/static/dist。开发请另开: cd web/frontend && npm run dev；"
        "生产请先: cd web/frontend && npm ci && npm run build"
    )


@app.get("/", tags=["internal"], include_in_schema=False)
def spa_index() -> FileResponse:
    index_path = DIST_DIR / "index.html"
    if not index_path.exists():
        raise AppError(
            ErrorCode.INTERNAL,
            "前端未构建：请先执行 cd web/frontend && npm ci && npm run build",
        )
    return FileResponse(
        index_path,
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-cache"},
    )


# E2E 钩子仅在 BINGGO_E2E=1 时安装（生产 run_dashboard 不得设置该变量）
from web.e2e_hooks import e2e_enabled, install_e2e_hooks

if e2e_enabled():
    install_e2e_hooks(app)
    logger.warning("BINGGO_E2E=1：已安装测试钩子（仅 127.0.0.1 /api/testing/e2e-state）")

_assets_dir = DIST_DIR / "assets"
if _assets_dir.is_dir():
    app.mount("/assets", StaticFiles(directory=_assets_dir), name="assets")
else:
    logger.error("未找到 web/static/dist/assets，静态资源将无法加载")
