from __future__ import annotations

import sqlite3
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Literal

from src.app_logging import get_logger
from src.account_context import (
    AccountContextUnavailable,
    capture_account_context_for_uid,
    capture_current_account_context,
)
from src.bilibili_auth import resolve_effective_uid
from src.bilibili_login import LoginCancelledError
from src.writer_lock import WriterLock, WriterLockBusy, writer_lock
from src.job_store import (
    compact_job_facts,
    finish_job,
    get_job,
    get_latest_job,
    has_unknown_outcome,
    insert_running_job,
    interrupted_cleanup,
    job_attention,
    mark_interrupted_running,
    prune_old_jobs,
    truncate_log_summary,
    update_job_progress,
)
from src.log_context import job_log_context
from src.log_span import log_event
from web.actions import TripleParticipateFailed, run_action
from web.cleanup import CleanupPreview
from web.event_hub import event_hub
from src.log_redact import redact_obj
from web.user_messages import JOB_ACTION_LABELS, format_participation_log, friendly_error, sanitize_log

logger = get_logger("job")

# 身份策略：每个 action 必须显式登记，未登记者默认拒绝启动。
#
#   unbound —— 不需要账号身份（仅 login：它的目的就是取得身份）
#   bound   —— 启动时做一次身份准入检查 + 审计标记；**不冻结凭据**
#   context —— 在 bound 基础上再捕获不可变 AccountContext
#              （Cookie/CSRF/UID/Proxy 快照），整个任务用同一份凭据
#
# 「bound」不等于「身份冻结」：refresh_all 之类的任务只在起步核对一次有效 UID，
# 之后走各自的客户端。它们目前的安全性部分依赖「任务运行期间禁止 Web 切号」
# （web/app.py 的 _reject_when_job_running）。若将来允许运行中切号，这些 action
# 要么升级为 context，要么在关键身份操作处重新验证。
IDENTITY_UNBOUND = "unbound"
IDENTITY_BOUND = "bound"
IDENTITY_CONTEXT = "context"

JOB_IDENTITY_POLICY: dict[str, str] = {
    "login": IDENTITY_UNBOUND,
    "refresh_all": IDENTITY_BOUND,
    "refresh_source": IDENTITY_BOUND,
    "refresh_watch": IDENTITY_BOUND,
    "refresh_status": IDENTITY_BOUND,
    # check_prize 读 @/回复/私信并标记已读，是账号态动作；轮转要求凭据整任务冻结，
    # 否则它会按"当前活跃 cookie"去查别的号的私信（SPEC §4.7）
    "check_prize": IDENTITY_CONTEXT,
    "clear_follows": IDENTITY_CONTEXT,
    "participate": IDENTITY_CONTEXT,
    "participate_triple": IDENTITY_CONTEXT,
}


def job_identity_policy(action: str) -> str:
    """返回 action 的身份策略；未登记的 action 视为需要绑定账号（默认拒绝放行）。"""
    return JOB_IDENTITY_POLICY.get(action, IDENTITY_BOUND)


def _publish_job_event(event: str, data: dict[str, Any]) -> None:
    try:
        event_hub.publish(event, redact_obj(data))
    except Exception:
        logger.exception("发布任务事件失败 event=%s", event)

JobState = Literal["idle", "running", "success", "error", "cancelled", "interrupted"]
JobSource = Literal["ui", "auto", "system"]
ProgressCallback = Callable[..., None]
_PROGRESS_DB_INTERVAL_SEC = 1.0
# 内存日志上限（完整轨迹仍以 binggo.log 为准；入库另截 16KB）
_MEMORY_LOG_MAX_BYTES = 256 * 1024


class JobIdentityMismatch(RuntimeError):
    """Job 创建时绑定的账号与执行前实际身份不一致。"""

    def __init__(self, *, bound_uid: str, effective_uid: int | None) -> None:
        effective = str(effective_uid) if effective_uid is not None else "未检测到"
        super().__init__(f"任务账号身份已变化：绑定 UID={bound_uid}，当前有效 UID={effective}")
        self.bound_uid = bound_uid
        self.effective_uid = effective_uid


@dataclass
class JobStatus:
    id: int | None = None
    state: JobState = "idle"
    action: str = ""
    label: str = ""
    source: str = "ui"
    account_uid: str | None = None
    started_at: int | None = None
    finished_at: int | None = None
    message: str = ""
    log: str = ""
    result: dict[str, Any] | None = None
    progress_step: int = 0
    progress_total: int = 0
    progress_message: str = ""
    error_kind: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "state": self.state,
            "action": self.action,
            "label": self.label,
            "source": self.source,
            "account_uid": self.account_uid,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "message": self.message,
            "log": self.log,
            "result": self.result,
            "progress_step": self.progress_step,
            "progress_total": self.progress_total,
            "progress_message": self.progress_message,
            "error_kind": self.error_kind,
            "attention": job_attention(self.state, self.result),
        }


def _is_disk_full(exc: Exception) -> bool:
    return getattr(getattr(exc, "orig", exc), "sqlite_errorcode", None) == sqlite3.SQLITE_FULL


def _is_cancel_exception(exc: BaseException) -> bool:
    """仅识别明确的取消异常文案，避免误伤「已取消关注」等业务错误。"""
    text = str(exc or "").strip()
    if not text:
        return False
    exact = {
        "任务已取消",
        "已取消扫码登录",
        "登录已取消",
        "用户取消",
        "用户已取消",
    }
    if text in exact:
        return True
    return text.startswith("任务已取消")


def _build_label(action: str, params: dict[str, Any]) -> str:
    label = JOB_ACTION_LABELS.get(action, action)
    if action == "participate" and params.get("dynamic_id"):
        label = f"{label} {params['dynamic_id']}"
    elif action == "refresh_source" and params.get("source_id"):
        label = f"{label} {params['source_id']}"
    elif action == "clear_follows":
        label = "执行清理" if params.get("dry_run") is False else "清理预演"
    return label


def _status_from_row(row: dict[str, Any]) -> JobStatus:
    state = str(row.get("state") or "idle")
    if state not in {"idle", "running", "success", "error", "cancelled", "interrupted"}:
        state = "error"
    return JobStatus(
        id=row.get("id"),
        state=state,  # type: ignore[arg-type]
        action=str(row.get("action") or ""),
        label=str(row.get("label") or ""),
        source=str(row.get("source") or "ui"),
        account_uid=(str(row["account_uid"]) if row.get("account_uid") is not None else None),
        started_at=row.get("started_at"),
        finished_at=row.get("finished_at"),
        message=str(row.get("message") or ""),
        log=str(row.get("log_summary") or ""),
        result=row.get("result") if isinstance(row.get("result"), dict) else None,
        progress_step=int(row.get("progress_step") or 0),
        progress_total=int(row.get("progress_total") or 0),
        progress_message=str(row.get("message") or ""),
        error_kind=row.get("error_kind"),
    )


def _copy_status(status: JobStatus) -> JobStatus:
    return replace(status, result=dict(status.result) if isinstance(status.result, dict) else status.result)


def _append_memory_log(current: str, chunk: str) -> str:
    if not chunk:
        return current
    merged = f"{current}\n{chunk}".strip() if current.strip() else chunk
    return truncate_log_summary(merged, max_bytes=_MEMORY_LOG_MAX_BYTES)


class JobRunner:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._status = JobStatus()
        self._cancel_event: threading.Event | None = None
        self._last_db_flush_at = 0.0
        self._run_started_mono: float | None = None
        # 仅多账号轮转设置：决定凭据从账号池按 uid 取，还是从当前活跃 cookie 取
        self._capture_uid: int | None = None
        self._cleanup_preview: CleanupPreview | None = None

    def recover_on_startup(self) -> None:
        """启动时：残留 running → interrupted；清理过期历史；加载最近快照。"""
        try:
            with writer_lock(owner="web:recovery"):
                marked = mark_interrupted_running()
                pruned = prune_old_jobs()
                latest = get_latest_job()
            if marked or pruned:
                logger.info("任务恢复：interrupted=%s pruned=%s", marked, pruned)
        except WriterLockBusy:
            logger.info("其他写任务正在运行，暂不接管其任务记录")
            return
        except Exception:
            logger.exception("任务恢复失败")
            return
        with self._lock:
            if self._status.state == "running" and self._status.id is not None:
                # 已有进行中任务（极端：recover 被重复调用）则不覆盖
                return
            if latest is not None and (
                self._status.state == "idle" and not self._status.action
            ):
                self._status = _status_from_row(latest)

    def get_status(self) -> JobStatus:
        with self._lock:
            return _copy_status(self._status)

    def is_running(self) -> bool:
        with self._lock:
            return self._status.state == "running"

    def start(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        source: JobSource | str = "ui",
        account_uid: str | int | None = None,
    ) -> bool:
        return self.try_start(action, params, source=source, account_uid=account_uid) is not None

    def try_start(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        source: JobSource | str = "ui",
        account_uid: str | int | None = None,
        capture_uid: int | None = None,
    ) -> int | None:
        """启动任务。

        `capture_uid` 只由多账号轮转传入：此时绑定的账号**故意**不是当前活跃账号，
        凭据按 uid 直接从账号池取（`capture_account_context_for_uid`），
        并跳过"绑定 UID 必须等于生效身份"的校验——那道校验守的是"任务创建后
        活跃账号被切走"，与轮转要表达的意图相反。身份正确性此时由捕获函数自身
        保证：存的 cookie 解析出的 uid 必须等于请求 uid，否则 fail-closed。
        """
        params = params or {}
        label = _build_label(action, params)
        now = int(time.time())
        source_s = str(source or "ui")
        account_uid_s = str(account_uid) if account_uid is not None else None
        # fail-closed：除 login 外，任何 action 都必须携带 account_uid。
        # 历史任务行的 account_uid 允许为 NULL 是 schema 兼容问题，不应扩大成
        # 运行时兼容——否则将来任何忘了绑 UID 的新入口都会静默跳过身份守卫。
        if job_identity_policy(action) != IDENTITY_UNBOUND and account_uid_s is None:
            raise ValueError(f"缺少 account_uid，拒绝启动任务：{action}")

        # 跨进程写者锁：Web 单任务槽只管本进程，CLI（docs/cli.md 的正式入口）
        # 同样会写 B 站与本地状态。拿不到就当作"已有任务在跑"，与内存槽被占同义。
        writer_lock = WriterLock(owner=f"web:{action}")
        if not writer_lock.acquire():
            logger.warning("写者锁被本机其他进程持有，拒绝启动 action=%s", action)
            return None

        with self._lock:
            if self._status.state == "running":
                writer_lock.release()
                return None
            previous = _copy_status(self._status)
            self._cancel_event = threading.Event()
            self._last_db_flush_at = 0.0
            # 先占槽再写库，避免持锁做 IO；id 稍后回填
            self._status = JobStatus(
                id=None,
                state="running",
                action=action,
                label=label,
                source=source_s,
                account_uid=account_uid_s,
                started_at=now,
                message="任务已启动…",
            )
            # 运行期私有，不进 JobStatus / 任务库 / SSE：它只影响凭据从哪取，
            # 不是任务的对外状态。单任务槽保证同时只有一个值有效。
            self._capture_uid = capture_uid

        try:
            # 只有持有独占写者锁时，才能确认旧的 running 行没有执行者。
            mark_interrupted_running(message="上次任务未留下完整记录，请先核对实际结果。")
            job_id = insert_running_job(
                action=action,
                label=label,
                source=source_s,
                params=params,
                account_uid=account_uid_s,
                message="任务已启动…",
                now=now,
            )
        except Exception:
            writer_lock.release()
            logger.exception("创建任务行失败 action=%s", action)
            with self._lock:
                if (
                    self._status.state == "running"
                    and self._status.id is None
                    and self._status.action == action
                    and self._status.started_at == now
                ):
                    self._status = previous
                    self._cancel_event = None
            raise

        with self._lock:
            if self._status.state != "running" or self._status.action != action:
                # 占槽已被清掉：避免留下幽灵 running 行
                writer_lock.release()
                logger.error("任务占槽状态异常，放弃启动 action=%s job_id=%s", action, job_id)
                try:
                    finish_job(
                        job_id,
                        state="interrupted",
                        message="任务启动被中断",
                        log_summary="",
                        error_kind="interrupted",
                        finished_at=int(time.time()),
                    )
                except Exception:
                    logger.exception("清理异常启动任务失败 job_id=%s", job_id)
                return None
            self._status.id = job_id
            cancel_event = self._cancel_event

        _publish_job_event(
            "job.created",
            {
                "id": job_id,
                "state": "running",
                "action": action,
                "source": source_s,
                "account_uid": account_uid_s,
                "label": label,
                "message": "任务已启动",
                "progress_step": 0,
                "progress_total": 0,
                "result": {},
            },
        )
        logger.info("任务启动 job_id=%s action=%s source=%s", job_id, action, source_s)
        thread = threading.Thread(
            target=self._run_worker,
            args=(job_id, action, params, cancel_event, writer_lock),
            daemon=True,
            name=f"job-{job_id}-{action}",
        )
        try:
            thread.start()
        except Exception:
            # "INSERT running + thread.start" 是一个逻辑启动事务：线程起不来
            # （系统资源不足等）时必须把 DB 行、内存槽和写者锁一起回滚，
            # 否则会留下永远不会终止的 running job，并把写者锁挂到进程退出。
            logger.exception("任务线程启动失败，回滚启动事务 job_id=%s action=%s", job_id, action)
            try:
                finish_job(
                    job_id,
                    state="error",
                    message="任务线程启动失败",
                    log_summary="",
                    error_kind="internal",
                    finished_at=int(time.time()),
                )
            except Exception:
                logger.exception("回滚任务行失败 job_id=%s", job_id)
            with self._lock:
                if self._status.id == job_id:
                    self._status = JobStatus(
                        id=job_id,
                        state="error",
                        action=action,
                        label=label,
                        source=source_s,
                        started_at=now,
                        finished_at=int(time.time()),
                        message="任务线程启动失败",
                        error_kind="internal",
                    )
                    self._cancel_event = None
            writer_lock.release()
            raise
        return job_id

    def cancel(self, expected_job_id: int | None = None) -> bool:
        with self._lock:
            if expected_job_id is not None and self._status.id != expected_job_id:
                return False
            if self._status.state != "running":
                return False
            if self._cancel_event:
                self._cancel_event.set()
            logger.info("任务取消请求 job_id=%s action=%s", self._status.id, self._status.action)
            return True

    def wait_until_terminal(
        self,
        job_id: int,
        *,
        timeout_sec: float,
        should_stop: Callable[[], bool] | None = None,
        poll_interval_sec: float = 2.0,
        initial_delay_sec: float = 0.8,
    ) -> JobStatus:
        """只读等待指定 job 离开 running；绝不 cancel。"""
        deadline = time.monotonic() + float(timeout_sec)
        if initial_delay_sec > 0:
            time.sleep(initial_delay_sec)
        last = self.resolve_job_status(job_id)
        while True:
            if should_stop and should_stop():
                return last
            status = self.resolve_job_status(job_id)
            last = status
            if status.state != "running":
                return status
            if time.monotonic() > deadline:
                raise TimeoutError(f"等待任务 #{job_id} 超时（超过 {int(timeout_sec)} 秒）")
            time.sleep(max(0.05, float(poll_interval_sec)))

    def resolve_job_status(self, job_id: int) -> JobStatus:
        current = self.get_status()
        if current.id == job_id:
            return current
        row = get_job(job_id)
        if row is not None:
            return _status_from_row(row)
        # 行已不存在：不要误用「当前其它任务」快照
        return JobStatus(
            id=job_id,
            state="interrupted",
            action=current.action if current.id == job_id else "",
            label=current.label if current.id == job_id else "",
            source=current.source if current.id == job_id else "system",
            message="任务记录已丢失",
            error_kind="interrupted",
            finished_at=int(time.time()),
        )

    def _make_progress_callback(self, job_id: int) -> ProgressCallback:
        def on_progress(
            *,
            step: int,
            total: int,
            message: str,
            log_append: str | None = None,
            qrcode_refreshed_at: int | None = None,
            login_phase: str | None = None,
            result_patch: dict[str, Any] | None = None,
            require_saved: bool = False,
        ) -> None:
            should_flush = False
            flush_payload: dict[str, Any] | None = None
            publish_progress = False
            progress_event: dict[str, Any] | None = None
            log_chunk: str | None = None
            with self._lock:
                if self._status.id != job_id or self._status.state != "running":
                    if require_saved:
                        raise OSError("任务已结束，无法继续保存进度")
                    return
                prev_step = self._status.progress_step
                prev_message = self._status.message
                self._status.progress_step = step
                self._status.progress_total = total
                self._status.progress_message = message
                self._status.message = message
                cleaned_chunk = ""
                if log_append:
                    cleaned_chunk = sanitize_log(log_append) or ""
                    if cleaned_chunk:
                        self._status.log = _append_memory_log(self._status.log, cleaned_chunk)
                        log_chunk = cleaned_chunk
                result_delta: dict[str, Any] | None = None
                result_touch = (
                    qrcode_refreshed_at is not None
                    or login_phase is not None
                    or result_patch is not None
                )
                if result_touch:
                    merged = dict(self._status.result or {})
                    if qrcode_refreshed_at is not None:
                        merged["qrcode_refreshed_at"] = qrcode_refreshed_at
                    if login_phase is not None:
                        merged["login_phase"] = login_phase
                    if result_patch is not None:
                        merged.update(result_patch)
                    self._status.result = merged
                    result_delta = {}
                    if login_phase is not None:
                        result_delta["login_phase"] = merged["login_phase"]
                    if qrcode_refreshed_at is not None:
                        result_delta["qrcode_refreshed_at"] = merged["qrcode_refreshed_at"]
                    if result_patch is not None:
                        result_delta.update(result_patch)
                now_mono = time.monotonic()
                login_touch = qrcode_refreshed_at is not None or login_phase is not None
                due = (now_mono - self._last_db_flush_at) >= _PROGRESS_DB_INTERVAL_SEC
                changed = (
                    step != prev_step
                    or message != prev_message
                    or result_touch
                    or bool(cleaned_chunk)
                )
                if changed:
                    publish_progress = True
                    progress_event = {
                        "id": job_id,
                        "step": self._status.progress_step,
                        "total": self._status.progress_total,
                        "message": self._status.message,
                    }
                    if result_delta and self._status.action != "clear_follows":
                        progress_event["result"] = result_delta
                if require_saved or step != prev_step or result_touch or login_touch or due:
                    should_flush = True
                    flush_payload = {
                        "step": self._status.progress_step,
                        "total": self._status.progress_total,
                        "message": self._status.message,
                        "log": self._status.log,
                        "result": dict(self._status.result) if self._status.result else None,
                    }
            if publish_progress and progress_event is not None:
                _publish_job_event("job.progress", progress_event)
            if log_chunk:
                _publish_job_event("job.log", {"id": job_id, "chunk": log_chunk})
            if should_flush and flush_payload is not None:
                try:
                    saved = update_job_progress(
                        job_id,
                        step=int(flush_payload["step"]),
                        total=int(flush_payload["total"]),
                        message=str(flush_payload["message"]),
                        log_summary=str(flush_payload["log"]),
                        result=flush_payload["result"],
                    )
                    if require_saved and not saved:
                        raise OSError("没有可写入的任务记录")
                    with self._lock:
                        if self._status.id == job_id:
                            self._last_db_flush_at = time.monotonic()
                except Exception:
                    if require_saved:
                        raise OSError("无法保存任务进度") from None
                    logger.exception("任务进度写库失败 job_id=%s", job_id)

        return on_progress

    def _apply_terminal(
        self,
        job_id: int,
        *,
        state: JobState,
        message: str,
        log: str,
        result: dict[str, Any] | None,
        error_kind: str | None,
        started_mono: float | None = None,
        cleanup_preview: CleanupPreview | None = None,
    ) -> None:
        finished_at = int(time.time())
        with self._lock:
            if self._status.id != job_id or self._status.state != "running":
                return
            progress_step = self._status.progress_step
            progress_total = self._status.progress_total
            # 任务终结即清空：它今天靠单任务槽保证不串号，但那是隐式依赖。
            # 将来多一个槽或多一条 resume 路径时，残留值的故障形态是
            # "请求静默地以上一个轮转账号的身份发出去"——正是身份策略要防的事。
            self._capture_uid = None
            if progress_total:
                progress_step = progress_total

        receipt: dict[str, Any] = dict(
            state=state, message=message, log_summary=log, result=result, error_kind=error_kind,
            progress_step=progress_step, progress_total=progress_total, finished_at=finished_at,
        )
        db_ok = compact = False
        try:
            db_ok = finish_job(job_id, **receipt)
        except Exception as exc:
            compact = _is_disk_full(exc)
            # SQLite 异常可能包含整条回执和参数，日志只记类型。
            logger.error("任务记录写入失败 job_id=%s type=%s", job_id, type(exc).__name__)

        if not db_ok:
            try:
                row = get_job(job_id)
                if row and row["state"] == state:
                    db_ok, compact = True, False
                elif row and row["state"] == "running":
                    if compact:
                        flags = {"receipt_incomplete": True}
                        if has_unknown_outcome(result or {}):
                            flags["outcome_unknown"] = True
                        facts = compact_job_facts(result or {})
                        receipt.update(message="本机记录不完整。" + message[:100], log_summary="", result={**facts, **flags})
                    try:
                        db_ok = finish_job(job_id, **receipt)
                    except Exception as retry_error:
                        if not compact or not facts or not _is_disk_full(retry_error):
                            raise
                        receipt["result"] = flags
                        db_ok = finish_job(job_id, **receipt)
            except Exception as exc:
                logger.error("任务记录仍未确认 job_id=%s type=%s", job_id, type(exc).__name__)

        if not db_ok or compact:
            result = {**(result or {}), "receipt_incomplete": True}
            message = "本机记录不完整。" + message

        if db_ok:
            try:
                prune_old_jobs()
            except Exception:
                logger.exception("清理历史任务失败 job_id=%s", job_id)

        duration_ms: int | None = None
        if started_mono is not None:
            duration_ms = max(0, int((time.perf_counter() - started_mono) * 1000))
        terminal = None
        with self._lock:
            if self._run_started_mono is not None:
                if duration_ms is None:
                    duration_ms = max(0, int((time.perf_counter() - self._run_started_mono) * 1000))
                self._run_started_mono = None
            if self._status.id == job_id:
                self._status.state = state
                self._status.finished_at = finished_at
                self._status.message = message
                self._status.log = log
                self._status.result = result
                self._status.progress_step = progress_step
                self._status.progress_total = progress_total
                self._status.error_kind = error_kind
                if (cleanup_preview and cleanup_preview.job_id == job_id and cleanup_preview.plan
                        and state == "success" and not (result or {}).get("receipt_incomplete")):
                    self._cleanup_preview = cleanup_preview
                terminal = self._status.to_dict()
        if terminal is not None:
            _publish_job_event("job.terminal", terminal)
        # 已通过「本 job 仍为 running」守卫：即使内存槽已被替换，仍写 job.end 便于轨迹对齐
        log_event(
            logger,
            f"任务结束 state={state} message={message}",
            event="job.end",
            component="job",
            duration_ms=duration_ms,
            error_kind=error_kind,
            state=state,
        )

    def _run_worker(
        self,
        job_id: int,
        action: str,
        params: dict[str, Any],
        cancel_event: threading.Event | None,
        writer_lock: WriterLock | None = None,
    ) -> None:
        try:
            self._run_worker_body(job_id, action, params, cancel_event)
        finally:
            if writer_lock is not None:
                writer_lock.release()

    def _consume_cleanup_preview_locked(self, job_id: int, params: dict[str, Any]) -> CleanupPreview | None:
        ref = params.get("preview_id")
        if params.get("dry_run") is not False:
            self._cleanup_preview = None
            return CleanupPreview(ref, job_id) if ref else None
        if not self._cleanup_preview or self._cleanup_preview.ref != ref:
            return None
        preview, self._cleanup_preview = self._cleanup_preview, None
        return preview

    def _run_worker_body(
        self,
        job_id: int,
        action: str,
        params: dict[str, Any],
        cancel_event: threading.Event | None,
    ) -> None:
        with self._lock:
            job_source = str(self._status.source or "ui")
            account_uid = self._status.account_uid
            capture_uid = self._capture_uid
            preview = self._consume_cleanup_preview_locked(job_id, params) if action == "clear_follows" else None
            started_mono = time.perf_counter()
            self._run_started_mono = started_mono
        with job_log_context(job_id=job_id, action=action, job_source=job_source):
            log_event(
                logger,
                f"任务启动 action={action} source={job_source}",
                event="job.start",
                component="job",
            )
            on_progress = self._make_progress_callback(job_id)
            try:
                # account_uid 为空表示 login 或历史/内部兼容任务；新建的 UI/auto
                # 任务由上层在创建时绑定 UID，这里只在真正执行动作前 fail-closed。
                # 轮转任务（capture_uid）跳过这道校验：它绑定的本来就不是活跃账号，
                # 身份正确性改由 capture_account_context_for_uid 自身保证。
                if (
                    capture_uid is None
                    and account_uid is not None
                    and job_identity_policy(action) != IDENTITY_UNBOUND
                ):
                    effective_uid = resolve_effective_uid()
                    if str(effective_uid) != account_uid:
                        raise JobIdentityMismatch(
                            bound_uid=account_uid,
                            effective_uid=effective_uid,
                        )
                account_context = None
                if account_uid is not None and job_identity_policy(action) == IDENTITY_CONTEXT:
                    account_context = (
                        capture_account_context_for_uid(expected_uid=capture_uid)
                        if capture_uid is not None
                        else capture_current_account_context(expected_uid=account_uid)
                    )

                run_kwargs = {
                    "on_progress": on_progress,
                    "cancel_event": cancel_event,
                }
                if account_context is not None:
                    run_kwargs["account_context"] = account_context
                if preview is not None:
                    run_kwargs["cleanup_preview"] = preview
                payload = run_action(action, params, **run_kwargs)
                if not isinstance(payload, dict):
                    raise RuntimeError("run_action 返回值无效")

                action_ok = payload.get("ok")
                if action_ok is None and action in {"participate", "participate_triple"}:
                    action_ok = False
                cancelled_flag = bool(payload.get("cancelled"))
                if cancel_event and cancel_event.is_set() and (not action_ok or cancelled_flag):
                    message = str(payload.get("message") or "任务已取消")
                    log = sanitize_log(str(payload.get("log") or message)) or message
                    result = payload.get("result") if isinstance(payload.get("result"), dict) else None
                    self._apply_terminal(
                        job_id,
                        state="cancelled",
                        message=message,
                        log=log,
                        result=result,
                        error_kind="cancelled",
                        started_mono=started_mono,
                    )
                    return

                state: JobState = "success" if action_ok else "error"
                message = str(payload.get("message") or "完成")
                log = self.get_status().log
                if payload.get("log"):
                    final_log = sanitize_log(str(payload.get("log")))
                    if final_log:
                        log = final_log
                incoming = payload.get("result")
                current = self.get_status()
                if action == "clear_follows" and isinstance(incoming, dict):
                    result = incoming
                elif isinstance(incoming, dict):
                    merged = dict(current.result or {})
                    merged.update(incoming)
                    result = merged
                elif current.result is not None:
                    result = current.result
                else:
                    result = None
                self._apply_terminal(
                    job_id,
                    state=state,
                    message=message,
                    log=log,
                    result=result,
                    error_kind=None if action_ok else (
                        "business_partial" if result and result.get("partial_failure") else "business"
                    ),
                    started_mono=started_mono,
                    cleanup_preview=preview,
                )
            except LoginCancelledError:
                self._apply_terminal(
                    job_id,
                    state="cancelled",
                    message="已取消扫码登录",
                    log="登录流程已结束",
                    result=None,
                    error_kind="cancelled",
                    started_mono=started_mono,
                )
            except TripleParticipateFailed as exc:
                logger.warning("三连参与未完成 job_id=%s dynamic_id=%s", job_id, exc.failed_dynamic_id)
                result = {
                    **(self.get_status().result or {}),
                    "partial_failure": True,
                    "failed_dynamic_id": exc.failed_dynamic_id,
                    "completed": exc.completed,
                    "outcome_unknown": any(item.get("outcome_unknown") for item in exc.completed),
                    "receipt_incomplete": any(item.get("receipt_incomplete") for item in exc.completed),
                }
                log = "\n\n".join(
                    f"{item.get('activity_title') or item.get('dynamic_id')}\n{format_participation_log(item)}"
                    for item in exc.completed
                )
                self._apply_terminal(
                    job_id, state="error", message=friendly_error(exc),
                    log=sanitize_log(log) or friendly_error(exc), result=result,
                    error_kind="business_partial", started_mono=started_mono,
                )
            except Exception as exc:
                checkpoint = interrupted_cleanup(self.get_status().result) if action == "clear_follows" else None
                if (cancel_event and cancel_event.is_set()) or _is_cancel_exception(exc):
                    cancel_msg = str(exc) if _is_cancel_exception(exc) else "任务已取消"
                    self._apply_terminal(
                        job_id,
                        state="cancelled",
                        message=cancel_msg,
                        log=sanitize_log(str(exc)) or cancel_msg,
                        result=checkpoint,
                        error_kind="cancelled",
                        started_mono=started_mono,
                    )
                    return
                logger.exception("任务失败 job_id=%s action=%s", job_id, action)
                result = checkpoint
                if action == "login":
                    current = self.get_status()
                    result = dict(current.result or {})
                    result["login_phase"] = "error"
                # error_kind 区分业务部分失败与内部程序异常（避免污染内部错误统计）
                if isinstance(exc, (JobIdentityMismatch, AccountContextUnavailable)):
                    error_kind = "identity"
                else:
                    error_kind = "internal"
                self._apply_terminal(
                    job_id,
                    state="error",
                    message=friendly_error(exc),
                    log=sanitize_log(traceback.format_exc()) or friendly_error(exc),
                    result=result,
                    error_kind=error_kind,
                    started_mono=started_mono,
                )


runner = JobRunner()
