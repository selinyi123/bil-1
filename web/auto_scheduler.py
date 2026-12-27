"""定时调度器仅向 JobRunner 投递任务，冲突时跳过本次，不取消在途任务。"""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from src.app_logging import get_logger
from src.bilibili_auth import resolve_effective_uid
from src.job_store import get_job
from src.log_redact import redact_obj, redact_text
from web.account_service import get_account_profile
from web.api_errors import AppError, require_matching_uid
from web.auto_config import (
    ACTION_LABELS,
    ALLOWED_CLICK_ACTIONS,
    JOB_POLL_INTERVAL_SEC,
    JOB_POLL_TIMEOUT_SEC,
    REFRESH_HOURS,
    TRIPLE_MINUTES,
)
from web.event_hub import event_hub
from web.job_runner import JobRunner, runner
from web.user_messages import friendly_error

logger = get_logger("auto")
# 固定 UTC+8，与 lottery_time / forward_parser 一致；避免 Windows 打包缺 tzdata 时启动失败
CN_TZ = timezone(timedelta(hours=8))
SchedulerState = Literal["idle", "running", "stopped", "fatal"]
STATE_LABELS = {
    "idle": "尚未启动",
    "running": "调度运行中",
    "stopped": "已停止",
    "fatal": "已停机",
}
REFRESH_STEPS = (
    {"action": "refresh_all", "label": "一键更新活动链接"},
    {"action": "refresh_watch", "label": "更新监控用户动态"},
    {"action": "refresh_status", "label": "刷新任务状态"},
)
_AUTO_SNAPSHOT_MIN_INTERVAL_SEC = 0.5
_AUTO_SNAPSHOT_LOG_LIMIT = 30


CHECK_PRIZE_MINUTE = 30


def _slot_datetime(slot_key: str) -> datetime | None:
    """解析槽 key（`2026-09-10-14-05`）；解析不出来返回 None，由调用方回落。"""
    parts = slot_key.split("-")
    if len(parts) < 5:
        return None
    try:
        return datetime(*(int(p) for p in parts[:5]), tzinfo=CN_TZ)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _pick(pool: list[int], ordinal: int) -> int:
    return sorted(pool)[ordinal % len(pool)]


def rotation_uid_for_slot(slot_key: str, pool: list[int]) -> int | None:
    """从时间槽派生本刻度轮到的账号，**不存游标**。

    序号是「当年第几天 + 小时 + 本小时第几个刻度」三项**相加**。相加而非相乘是
    关键：任何乘数 k 都会在 `k % len(pool) == 0` 的池规模上让那一项整个消失，
    而乘 1 对每种池规模都有效（`gcd(1, n) = 1`）。原先用 `时*12`，12 的因数
    2/3/4/6/12 个账号时小时项失效，每个 uid 的动作时刻永久固定在同一组「分」上——
    那既不公平，也是可长期观测的关联签名。

    同一个槽恒定映射到同一账号：重启、崩溃、跳过刻度都不影响映射，因为它压根
    不记得上一轮发生过什么（`AGENTS.md` 机制判据）。

    代价是增删账号会让映射整体平移：轮转不承诺公平配额，只承诺每个号都会轮到。
    """
    at = _slot_datetime(slot_key) if pool else None
    if at is None:
        return None
    return _pick(pool, at.timetuple().tm_yday + at.hour + at.minute // 5)


def check_prize_uid_for_slot(slot_key: str, pool: list[int]) -> int | None:
    """中奖深检刻度轮到的账号。序号与三连**不同**，因为整点会退化。

    `REFRESH_HOURS` 全是 3 的倍数，直接套 `时*12` 会得到 36 的倍数，而 36 能被
    2/3/4/6/12 整除——那些池规模下一整天八次全部轮到同一个号。所以用「本日第几个
    整点」（0..7）作为小时项。

    当天序数同样只能**相加**：早先写成 `yday * 8`，而 8 对 2/4/8 取模为 0，
    那两三种最常见的池规模下当天序数整项消失，`00:30` 的深检永远归 uid 最小的号。
    与 `rotation_uid_for_slot` 同一个教训——乘数会在它的因数上把整项抹掉。
    """
    at = _slot_datetime(slot_key) if pool else None
    hours = sorted(REFRESH_HOURS)
    if at is None or at.hour not in hours:
        return None
    return _pick(pool, at.timetuple().tm_yday + hours.index(at.hour))


class _RecentKeys:
    """有上限的已处理刻度集合：只回答"这个 key 处理过吗"，超量丢最旧的。

    刻度 key 按天递增，永不复用，所以旧 key 没有保留价值；无上限的 set 在长跑
    进程里会一直涨（三类合计每天约 184 个）。
    """

    __slots__ = ("_keys", "_order")

    def __init__(self, maxlen: int = 512) -> None:
        self._keys: set[str] = set()
        self._order: deque[str] = deque(maxlen=maxlen)

    def add(self, key: str) -> None:
        if key in self._keys:
            return
        if len(self._order) == self._order.maxlen:
            self._keys.discard(self._order[0])
        self._order.append(key)
        self._keys.add(key)

    def __contains__(self, key: object) -> bool:
        return key in self._keys

    def __len__(self) -> int:
        return len(self._keys)


class CollisionError(RuntimeError):
    """本机已有写任务在跑（Web 任务或 CLI），本时间槽跳过。

    不再触发停机：一次撞车让调度器死到人工重启，属于 AGENTS.md 机制判据里
    拒绝的"一次失败长期降级"。「同一时刻只有一个写者」的正确性由
    src/writer_lock.py 的跨进程锁保证，调度器只负责韧性。
    """


@dataclass
class LogEntry:
    ts: str
    level: str
    message: str


@dataclass
class SchedulerStatus:
    state: SchedulerState = "idle"
    message: str = "尚未启动"
    started_at: str | None = None
    stopped_at: str | None = None
    fatal_error: str | None = None
    last_tick_at: str | None = None
    current_phase: str = ""
    next_hint: str = ""
    last_click: dict[str, Any] | None = None
    rotate_accounts: bool = False
    refresh_batch_key: str | None = None
    triple_slot_key: str | None = None
    check_prize_slot_key: str | None = None
    refresh_pipeline: dict[str, Any] = field(default_factory=dict)
    next_slot: dict[str, Any] | None = None
    job_probe: dict[str, Any] | None = None
    server_now: str = ""
    server_now_unix: int = 0
    logs: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "state_label": STATE_LABELS.get(self.state, self.state),
            "message": self.message,
            "started_at": self.started_at,
            "stopped_at": self.stopped_at,
            "fatal_error": self.fatal_error,
            "last_tick_at": self.last_tick_at,
            "current_phase": self.current_phase,
            "next_hint": self.next_hint,
            "rotate_accounts": self.rotate_accounts,
            "next_slot": self.next_slot,
            "last_click": self.last_click,
            "refresh_batch_key": self.refresh_batch_key,
            "triple_slot_key": self.triple_slot_key,
            "check_prize_slot_key": self.check_prize_slot_key,
            "refresh_pipeline": self.refresh_pipeline or _idle_pipeline(),
            "job_probe": self.job_probe,
            "server_now": self.server_now,
            "server_now_unix": self.server_now_unix,
            "logs": list(self.logs),
            "schedule": {
                "refresh_hours": sorted(REFRESH_HOURS),
                "triple_minutes": sorted(TRIPLE_MINUTES),
                "actions": [
                    {"action": key, "label": ACTION_LABELS[key]}
                    for key in sorted(ALLOWED_CLICK_ACTIONS)
                ],
            },
        }


class AutoScheduler:
    def __init__(self, job_runner: JobRunner | None = None) -> None:
        self._runner = job_runner or runner
        self._lock = threading.Lock()
        self._lifecycle = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._logs: deque[LogEntry] = deque(maxlen=200)
        self._status = SchedulerStatus(refresh_pipeline=_idle_pipeline())
        # 已处理刻度：只用于同一刻度不重复触发，key 按天递增，长跑进程需设上限。
        # 三类合计每天约 184 个 key，保留两天足够覆盖"批次跨天补跑"。
        self._done_refresh: _RecentKeys = _RecentKeys()
        self._done_triple: _RecentKeys = _RecentKeys()
        self._done_check_prize: _RecentKeys = _RecentKeys()
        self._snapshot_timer: threading.Timer | None = None
        self._last_snapshot_mono = 0.0
        self._snapshot_pending = False

    def get_status(self) -> dict[str, Any]:
        now = datetime.now(CN_TZ)
        slot = _next_slot(now)
        probe = _probe_job(self._runner)
        with self._lock:
            snapshot = self._status.to_dict()
            snapshot["logs"] = [
                {"ts": e.ts, "level": e.level, "message": e.message} for e in list(self._logs)[-80:]
            ]
        # 读请求不能覆盖调度循环上一次推送的刻度，尤其是休眠唤醒后的首次查询。
        snapshot.update(
            next_slot=slot,
            next_hint=slot.get("hint") or "",
            job_probe=probe,
            server_now=now.strftime("%Y-%m-%d %H:%M:%S"),
            server_now_unix=int(now.timestamp()),
        )
        return redact_obj(snapshot)

    def start(self, *, rotate_accounts: bool = False) -> dict[str, Any]:
        """启动调度器。`rotate_accounts` 只作用于本次运行，不持久化。

        调度器自身重启即停，开关比它活得久没有意义——那会造成"我以为没开轮转，
        一按启动就开始用多个号操作"。默认关闭，每次启动显式勾选。
        """
        with self._lifecycle:
            return self._start(rotate_accounts)

    def _start(self, rotate_accounts: bool) -> dict[str, Any]:
        if self._thread and self._thread.is_alive():
            if not self._stop_event.is_set():
                raise RuntimeError("调度器已在运行")
            self._thread.join()
        # 轮转判定会写日志，必须在"已在运行"检查之后：否则对运行中的调度器
        # 再点一次启动，会先往运维日志里写一条轮转结论，再抛"调度器已在运行"。
        pool = self._rotation_pool() if rotate_accounts else []
        rotate = bool(rotate_accounts) and self._rotation_is_available(pool)
        with self._lock:
            self._stop_event = threading.Event()
            self._status.state = "running"
            self._status.message = "调度器运行中"
            self._status.started_at = _now_iso()
            self._status.stopped_at = None
            self._status.fatal_error = None
            self._status.rotate_accounts = rotate
            self._status.current_phase = "等待下一刻度"
            self._status.refresh_batch_key = None
            self._status.refresh_pipeline = _idle_pipeline()
            self._thread = threading.Thread(target=self._loop, name="binggo-auto-scheduler", daemon=True)
            self._thread.start()
        self._log("info", "调度器已启动，按计划刷新、参与和检查中奖")
        if rotate:
            self._log("info", f"多账号轮转已启用：{len(pool)} 个账号按刻度依次参与")
            self._warn_if_accounts_share_exit_ip(pool)
            self._warn_if_enhance_is_shared(pool)
        self._schedule_auto_snapshot(force=True)
        return self.get_status()

    def _rotation_pool(self) -> list[int]:
        from src.account_pool import list_accounts

        return [int(item["uid"]) for item in list_accounts() if item.get("uid")]

    def _rotation_is_available(self, pool: list[int]) -> bool:
        """env 覆盖身份时拒绝轮转：`BILI_COOKIE` 表达的是"所有请求都用这个身份"。"""
        if os.environ.get("BILI_COOKIE", "").strip():
            self._log("warn", "BILI_COOKIE 环境变量覆盖身份，本次不启用多账号轮转")
            return False
        if len(pool) < 2:
            self._log("info", "账号池不足 2 个，本次不启用多账号轮转")
            return False
        return True

    def _warn_if_accounts_share_exit_ip(self, pool: list[int]) -> None:
        """未配独立代理的账号会共用出口 IP。只警告，不阻止——那是你的运维判断。"""
        from src.account_pool import get_account_proxy

        without = [uid for uid in pool if not get_account_proxy(uid)]
        if len(without) >= 2:
            self._log(
                "warn",
                f"{len(without)} 个账号未配置独立代理（{', '.join(str(u) for u in without)}），"
                "将共用同一出口 IP",
            )

    def _warn_if_enhance_is_shared(self, pool: list[int]) -> None:
        """只统计实际使用共享配置的轮转账号。"""
        from src.config_files import config_json_path
        from src.participate_enhance import load_participate_enhance

        count = sum(not config_json_path("participate_enhance.json", uid).exists() for uid in pool)
        if count < 2:
            return
        config = load_participate_enhance()
        shared: list[str] = []
        at_users = config.get("at_users") or []
        if at_users:
            shared.append(f"@ 好友 {len(at_users)} 个")
        if str(config.get("topic") or "").strip():
            shared.append("话题标签")
        if shared:
            self._log(
                "warn",
                f"{count} 个轮转账号共用{'、'.join(shared)}，请确认这些设置适用于每个账号",
            )

    def stop(self, *, reason: str = "用户停止") -> dict[str, Any]:
        """只停止本调度器，绝不取消抽奖端任务。"""
        with self._lifecycle:
            with self._lock:
                self._stop_event.set()
            # 只等调度线程退出，不能持有它需要的状态锁，也不等待或取消 Job。
            if self._thread and self._thread.is_alive():
                self._thread.join()
            with self._lock:
                if self._status.state == "running":
                    self._status.state = "stopped"
                    self._status.message = reason
                    self._status.stopped_at = _now_iso()
                    self._status.current_phase = ""
                    self._status.refresh_batch_key = None
                    self._status.refresh_pipeline = _idle_pipeline()
            self._log("warn", f"调度器已停止：{reason}")
            self._schedule_auto_snapshot(force=True)
            return self.get_status()

    def _fatal(self, message: str) -> None:
        with self._lock:
            if self._stop_event.is_set():
                return
            self._stop_event.set()
            self._status.state = "fatal"
            self._status.message = "因严重错误已停机"
            self._status.fatal_error = message
            self._status.stopped_at = _now_iso()
            self._status.current_phase = "已停机"
            if self._status.refresh_pipeline.get("active"):
                # 停止等待无法证明在途任务失败，不把它记到上一个批次。
                self._status.refresh_batch_key = None
                self._status.refresh_pipeline = _idle_pipeline()
        self._log("error", f"致命停机：{message}")
        self._schedule_auto_snapshot(force=True)

    def _log(self, level: str, message: str) -> None:
        entry = LogEntry(ts=_now_iso(), level=level, message=redact_text(message))
        with self._lock:
            self._logs.append(entry)
        self._publish_auto_log(entry)

    def _set_phase(
        self, phase: str, message: str | None = None, *, refresh_result: tuple[str, list[str]] | None = None
    ) -> None:
        slot = _next_slot(datetime.now(CN_TZ))
        with self._lock:
            if refresh_result is not None:
                # 批次、步骤和阶段一次发布，避免已完成的批次仍显示「等待结束」。
                key, completed = refresh_result
                pipeline = _idle_pipeline()
                if completed:
                    for i, step in enumerate(pipeline["steps"]):
                        step["status"] = completed[i] if i < len(completed) else "skipped"
                self._status.refresh_batch_key = key if completed else None
                self._status.refresh_pipeline = pipeline
            elif (
                self._status.current_phase == phase
                and (message is None or self._status.message == message)
                and self._status.next_slot == slot
            ):
                return
            self._status.current_phase = phase
            if message is not None:
                self._status.message = message
            self._status.next_slot = slot
            self._status.next_hint = slot.get("hint") or ""
        self._schedule_auto_snapshot()

    def _publish_auto_log(self, entry: LogEntry) -> None:
        try:
            event_hub.publish(
                "auto.log",
                {
                    "level": entry.level,
                    "message": entry.message,
                    "log_ts": entry.ts,
                },
            )
        except Exception:
            logger.exception("发布 auto.log 失败")

    def _schedule_auto_snapshot(self, *, force: bool = False) -> None:
        """变更合并推送；fatal/stopped/启停 force 立即发。"""
        with self._lock:
            if force:
                if self._snapshot_timer is not None:
                    self._snapshot_timer.cancel()
                    self._snapshot_timer = None
                self._snapshot_pending = False
                should_emit_now = True
            else:
                now = time.monotonic()
                elapsed = now - self._last_snapshot_mono
                if elapsed >= _AUTO_SNAPSHOT_MIN_INTERVAL_SEC:
                    should_emit_now = True
                    if self._snapshot_timer is not None:
                        self._snapshot_timer.cancel()
                        self._snapshot_timer = None
                    self._snapshot_pending = False
                else:
                    should_emit_now = False
                    self._snapshot_pending = True
                    if self._snapshot_timer is None:
                        delay = max(0.05, _AUTO_SNAPSHOT_MIN_INTERVAL_SEC - elapsed)

                        def _fire() -> None:
                            with self._lock:
                                if self._snapshot_timer is not threading.current_thread():
                                    return
                                self._snapshot_timer = None
                                if not self._snapshot_pending:
                                    return
                                self._snapshot_pending = False
                            self._emit_auto_snapshot()

                        self._snapshot_timer = threading.Timer(delay, _fire)
                        self._snapshot_timer.daemon = True
                        self._snapshot_timer.start()
        if should_emit_now:
            self._emit_auto_snapshot()

    def _emit_auto_snapshot(self) -> None:
        try:
            payload = self.get_status()
            logs = payload.get("logs")
            if isinstance(logs, list) and len(logs) > _AUTO_SNAPSHOT_LOG_LIMIT:
                payload = dict(payload)
                payload["logs"] = logs[-_AUTO_SNAPSHOT_LOG_LIMIT:]
            event_hub.publish("auto.snapshot", payload)
            with self._lock:
                self._last_snapshot_mono = time.monotonic()
        except Exception:
            logger.exception("发布 auto.snapshot 失败")

    def _set_pipeline(
        self, *, active: bool, step_index: int = -1, waiting: bool = False, completed: list[str] | None = None
    ) -> None:
        pipeline = _idle_pipeline()
        steps = pipeline["steps"]
        for step, result in zip(steps, completed or []):
            step["status"] = result
        with self._lock:
            if active and step_index >= 0:
                pipeline.update(active=True, step_index=step_index, waiting=waiting)
                if waiting:
                    # 从提交切换到等待终态时保留前面步骤的实际结果。
                    steps[:step_index] = self._status.refresh_pipeline["steps"][:step_index]
                steps[step_index]["status"] = "waiting" if waiting else "active"
            if self._status.refresh_pipeline == pipeline:
                return
            self._status.refresh_pipeline = pipeline
        self._schedule_auto_snapshot()

    def _loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                now = datetime.now(CN_TZ)
                with self._lock:
                    self._status.last_tick_at = now.strftime("%Y-%m-%d %H:%M:%S")

                if now.hour in REFRESH_HOURS and now.minute == 0:
                    key = f"{now:%Y-%m-%d-%H}"
                    if key not in self._done_refresh:
                        self._run_refresh_batch(key)
                        continue

                key = self._due_check_prize_key(now)
                if key is not None:
                    self._run_check_prize_slot(key)
                    continue

                if now.hour not in REFRESH_HOURS and now.minute in TRIPLE_MINUTES:
                    key = f"{now:%Y-%m-%d-%H-%M}"
                    if key not in self._done_triple:
                        self._run_triple_slot(key)
                        continue

                if self._status.state == "running":
                    self._set_phase("等待下一刻度", "调度器运行中")
                self._stop_event.wait(1.0)
        except CollisionError as exc:
            # 兜底：正常路径已在批次/刻度内部消化撞车，走到这里也只跳过不停机。
            self._log("warn", f"任务撞车，本次调度跳过：{exc}")
            self._set_phase("等待下一刻度", "已有写任务在运行，跳过本次")
        except Exception as exc:
            logger.exception("定时调度未预期错误")
            self._fatal(f"未预期错误：{friendly_error(exc)}")

    def _run_refresh_batch(self, key: str) -> None:
        self._set_phase("刷新批次", f"开始刷新批次 {key}")
        self._log("info", f"刷新批次开始 {key}：一键更新 → 监控动态 → 刷新状态")
        completed: list[str] = []
        try:
            for index, item in enumerate(REFRESH_STEPS):
                if self._stop_event.is_set():
                    self._set_pipeline(active=False)
                    return
                self._set_pipeline(active=True, step_index=index, completed=completed)
                try:
                    outcome = self._click_and_wait(item["action"], pipeline_index=index)
                    if outcome.get("skipped"):
                        completed.append("skipped")
                    elif (attention := (outcome.get("job") or {}).get("attention")) in {"partial", "incomplete", "unknown"}:
                        completed.append(attention)
                    else:
                        completed.append("done")
                except CollisionError:
                    raise
                except Exception as exc:
                    if _is_hard_failure(exc):
                        raise
                    kind = getattr(exc, "error_kind", None)
                    completed.append({"business_partial": "partial", "cancelled": "cancelled"}.get(kind, "error"))
                    self._log("warn", f"「{item['label']}」业务结束：{exc}，继续下一项")
            labels = {"skipped": "已跳过", "partial": "部分完成", "cancelled": "已取消", "error": "失败",
                      "incomplete": "记录不全", "unknown": "待核实"}
            issues = [f"{s['label']}{labels[r]}" for s, r in zip(REFRESH_STEPS, completed) if r in labels]
            summary = "刷新批次已完成" if not issues else "刷新批次结束，" + "，".join(issues)
            self._log("warn" if issues else "info", f"{key} {summary}")
        except CollisionError as exc:
            # 已有写任务在跑（Web 或 CLI）：跳过本时间槽，下个槽照常，不停机。
            self._log("warn", f"刷新批次 {key} 撞车已跳过：{exc}")
            summary = "已有写任务在运行，跳过剩余步骤" if completed else "已有写任务在运行，跳过本批次"
        except Exception as exc:
            if _is_hard_failure(exc):
                self._fatal(str(exc))
                return
            self._log("error", f"刷新批次中断 {key}：{exc}")
            summary = f"刷新批次异常已跳过：{exc}"
        self._done_refresh.add(key)
        self._set_phase("等待下一刻度", summary, refresh_result=(key, completed))

    def _run_triple_slot(self, key: str) -> None:
        with self._lock:
            rotating = self._status.rotate_accounts
        rotate_to_uid = rotation_uid_for_slot(key, self._rotation_pool()) if rotating else None
        suffix = f"（账号 {rotate_to_uid}）" if rotate_to_uid else ""
        self._set_phase("三连参与", f"触发三连参与 {key}{suffix}")
        self._log("info", f"三连参与刻度 {key}{suffix}")
        try:
            outcome = self._click_and_wait("participate_triple", rotate_to_uid=rotate_to_uid)
            if self._stop_event.is_set() and not outcome.get("job"):
                return
            self._done_triple.add(key)
            with self._lock:
                self._status.triple_slot_key = key
            if outcome and outcome.get("skipped"):
                msg = str(outcome.get("message") or "当前没有可参与活动，已跳过")
                self._log("info", f"三连参与已跳过：{msg}")
                self._set_phase("等待下一刻度", msg)
            else:
                self._set_phase("等待下一刻度", "三连参与已完成")
        except CollisionError as exc:
            self._log("warn", f"三连参与刻度 {key} 撞车已跳过：{exc}")
            self._done_triple.add(key)
            self._set_phase("等待下一刻度", "已有写任务在运行，跳过本刻度")
        except Exception as exc:
            if _is_hard_failure(exc):
                self._fatal(str(exc))
                return
            self._log("info", f"三连参与已跳过：{exc}")
            self._done_triple.add(key)
            self._set_phase("等待下一刻度", f"已跳过：{exc}")

    def _due_check_prize_key(self, now: datetime) -> str | None:
        """本刻度该不该跑中奖深检；不该跑返回 None。

        深检挂在整点小时的 `:30`（`:00` 是刷新批次，三连只在非整点小时）。但
        `_run_refresh_batch` 会**同步阻塞整个调度线程**，三次 `_wait_until_terminal`
        上限六小时——用 `minute == 30` 精确匹配的话，批次跑到 `:47` 才返回时那一
        刻度根本不被求值，静默消失。

        所以判据是「已过 `:30` 且本小时还没跑过」，槽 key 固定用 `:30` 以保证
        补跑时选到的账号与准点跑一致。
        """
        if now.hour not in REFRESH_HOURS or now.minute < CHECK_PRIZE_MINUTE:
            return None
        key = f"{now:%Y-%m-%d-%H}-{CHECK_PRIZE_MINUTE:02d}"
        return None if key in self._done_check_prize else key

    def _run_check_prize_slot(self, key: str) -> None:
        """整点 :30 的中奖深检。轮转序号与三连不同，见 check_prize_uid_for_slot。"""
        with self._lock:
            rotating = self._status.rotate_accounts
        rotate_to_uid = check_prize_uid_for_slot(key, self._rotation_pool()) if rotating else None
        suffix = f"（账号 {rotate_to_uid}）" if rotate_to_uid else ""
        self._set_phase("中奖深检", f"触发中奖深检 {key}{suffix}")
        self._log("info", f"中奖深检刻度 {key}{suffix}")
        try:
            outcome = self._click_and_wait("check_prize", rotate_to_uid=rotate_to_uid)
            if self._stop_event.is_set() and not outcome.get("job"):
                return
            self._done_check_prize.add(key)
            with self._lock:
                self._status.check_prize_slot_key = key
            self._set_phase("等待下一刻度", (outcome or {}).get("message") or "中奖深检已完成")
        except CollisionError as exc:
            self._log("warn", f"中奖深检刻度 {key} 撞车已跳过：{exc}")
            self._done_check_prize.add(key)
            self._set_phase("等待下一刻度", "已有写任务在运行，跳过本刻度")
        except Exception as exc:
            if _is_hard_failure(exc):
                self._fatal(str(exc))
                return
            self._log("info", f"中奖深检已跳过：{exc}")
            self._done_check_prize.add(key)
            self._set_phase("等待下一刻度", f"已跳过：{exc}")

    def _click_and_wait(
        self,
        action: str,
        *,
        pipeline_index: int | None = None,
        rotate_to_uid: int | None = None,
    ) -> dict[str, Any]:
        if action not in ALLOWED_CLICK_ACTIONS:
            raise ValueError(f"禁止的操作：{action}")

        label = ACTION_LABELS.get(action, action)
        if self._stop_event.is_set():
            return {"skipped": True, "message": "调度已停止", "job": None}
        self._set_phase(f"点击：{label}", f"正在点击「{label}」")
        self._log("info", f"点击按钮：{label} ({action})")

        if self._runner.is_running():
            current = self._runner.get_status().to_dict()
            raise CollisionError(
                f"准备点击「{label}」时发现抽奖端仍有任务在运行"
                f"（action={current.get('action')}, message={current.get('message')}）"
            )

        # 前置政策与 /api/jobs 一致（P2 #18）：未登录 / LLM 未就绪时跳过本次调度（soft），不崩溃。
        from web.app import validate_job_prerequisites

        try:
            # 轮转时必须查轮转到的号：活跃号的登录态与本次要用的身份无关
            account = get_account_profile(rotate_to_uid)
            validate_job_prerequisites(action, account)
            effective_uid = rotate_to_uid if rotate_to_uid is not None else resolve_effective_uid()
            effective_uid = require_matching_uid(account, effective_uid, None)
        except AppError as exc:
            self._log("warn", f"跳过「{label}」：{exc}（本次调度不执行）")
            return {"skipped": True, "message": str(exc), "job": None}

        params = {"from_auto": True} if action == "participate_triple" else {}
        # 账号检查可能耗时，停止和投递必须在同一把锁里决定先后。
        with self._lock:
            if self._stop_event.is_set():
                return {"skipped": True, "message": "调度已停止", "job": None}
            job_id = self._runner.try_start(
                action, params, source="auto", account_uid=str(effective_uid),
                capture_uid=rotate_to_uid,
            )
            if job_id is None:
                raise CollisionError(f"点击「{label}」失败：已有任务正在运行")
            self._status.last_click = {
                "action": action,
                "label": label,
                "at": _now_iso(),
                "response_ok": True,
                "job_id": job_id,
            }
        self._schedule_auto_snapshot(force=False)

        if pipeline_index is not None:
            self._set_pipeline(active=True, step_index=pipeline_index, waiting=True)

        final = self._wait_until_terminal(job_id, label)
        if self._stop_event.is_set():
            return {"skipped": True, "message": "调度已停止", "job": final or {"id": job_id}}
        state = str(final.get("state") or "")
        msg = str(final.get("message") or "")
        result = final.get("result") if isinstance(final.get("result"), dict) else {}
        if result.get("skipped") or (
            action == "participate_triple" and state == "error" and _is_triple_empty_skip(msg)
        ):
            return {"skipped": True, "message": msg, "job": final}
        if state == "cancelled":
            exc = RuntimeError(msg or f"「{label}」已取消")
            exc.error_kind = self._resolve_error_kind(job_id, final) or "cancelled"  # type: ignore[attr-defined]
            raise exc
        if state in {"error", "interrupted"}:
            exc = RuntimeError(msg or f"「{label}」以 {state} 结束")
            exc.error_kind = self._resolve_error_kind(job_id, final)  # type: ignore[attr-defined]
            raise exc
        if state != "success":
            raise RuntimeError(msg or f"「{label}」异常结束：state={state}")
        return {"skipped": False, "message": msg, "job": final}

    def _wait_until_terminal(self, job_id: int, label: str) -> dict[str, Any]:
        """按 job id 只读轮询至终态。绝不 cancel。"""
        deadline = time.monotonic() + JOB_POLL_TIMEOUT_SEC
        self._set_phase(f"等待结束：{label}", f"已点击「{label}」，等待抽奖端自行结束…")
        self._stop_event.wait(0.8)
        last: dict[str, Any] = {}
        while not self._stop_event.is_set():
            if time.monotonic() > deadline:
                raise RuntimeError(f"等待「{label}」超时（超过 {int(JOB_POLL_TIMEOUT_SEC)} 秒）")
            job = self._runner.resolve_job_status(job_id).to_dict()
            last = job
            state = str(job.get("state") or "")
            if state != "running":
                msg = str(job.get("message") or state or "done")
                self._log("info", f"「{label}」已结束：state={state} · {msg}")
                return job
            detail = str(job.get("progress_message") or job.get("message") or "")
            if detail:
                self._set_phase(f"等待结束：{label}", detail)
            self._stop_event.wait(JOB_POLL_INTERVAL_SEC)
        return last

    def _resolve_error_kind(self, job_id: int, final: dict[str, Any]) -> str | None:
        """优先取终态的 error_kind，旧回执缺字段时回读数据库。"""
        kind = final.get("error_kind")
        if isinstance(kind, str) and kind:
            return kind
        try:
            row = get_job(job_id)
        except Exception:
            row = None
        if isinstance(row, dict):
            kind = row.get("error_kind")
            if isinstance(kind, str) and kind:
                return kind
        return None


def _probe_job(job_runner: JobRunner) -> dict[str, Any]:
    job = job_runner.get_status().to_dict()
    state = str(job.get("state") or "idle")
    return {
        "ok": True,
        "reachable": True,
        "job_state": state,
        "job_attention": job.get("attention") or "",
        "job_id": job.get("id"),
        "job_action": str(job.get("action") or ""),
        "job_message": str(job.get("message") or ""),
        "job_label": str(job.get("label") or ""),
        "checked_at": _now_iso(),
    }


def _idle_pipeline() -> dict[str, Any]:
    return {
        "active": False,
        "step_index": -1,
        "waiting": False,
        "steps": [{**item, "status": "pending", "index": i} for i, item in enumerate(REFRESH_STEPS)],
    }


def _is_triple_empty_skip(message: str) -> bool:
    text = str(message or "")
    markers = ("没有可参与", "当前列表没有", "无可参与", "已跳过")
    return any(marker in text for marker in markers)


_HARD_ERROR_KINDS = frozenset({"internal", "business", "network", "identity"})
_SOFT_ERROR_KINDS = frozenset({"business_partial", "cancelled"})


# P2 #19：优先按 error_kind 结构化判定严重程度；无 error_kind 时保留字符串兜底。
def _is_hard_failure(exc: BaseException) -> bool:
    if isinstance(exc, CollisionError):
        # 撞车是"资源忙"，不是系统致命错误：由调用方跳过本时间槽处理。
        return False
    error_kind = getattr(exc, "error_kind", None)
    if isinstance(error_kind, str) and error_kind:
        if error_kind in _HARD_ERROR_KINDS:
            return True
        if error_kind in _SOFT_ERROR_KINDS:
            return False
    if _is_triple_empty_skip(str(exc)):
        return False
    text = str(exc)
    soft_markers = ("没有可参与", "当前列表没有", "无可参与", "已跳过")
    if any(m in text for m in soft_markers):
        return False
    hard_markers = (
        "连接",
        "timeout",
        "Timeout",
        "ConnectError",
        "等待「",
        "HTTP 5",
        "扫码登录",
        "LLM",
        "Cookie",
        "401",
    )
    return any(m in text for m in hard_markers)


def get_upcoming_slots(count: int = 3) -> list[dict[str, Any]]:
    """返回接下来最近的 count 个调度槽（供 Web API 展示用，只读）。"""
    slots: list[dict[str, Any]] = []
    seen: set[tuple[str, str | None]] = set()
    cursor = datetime.now(CN_TZ)
    guard = 0
    while len(slots) < count and guard < 24 * 60 * 2:
        guard += 1
        slot = _next_slot(cursor)
        key = (str(slot.get("kind")), str(slot.get("at")))
        if slot.get("kind") != "none" and key not in seen:
            seen.add(key)
            slots.append(slot)
        cursor = cursor + timedelta(minutes=1)
    return slots


def _now_iso() -> str:
    return datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _next_slot(now: datetime) -> dict[str, Any]:
    for offset_min in range(1, 24 * 60 + 1):
        candidate = now.replace(second=0, microsecond=0) + timedelta(minutes=offset_min)
        h, m = candidate.hour, candidate.minute
        if h in REFRESH_HOURS and m == 0:
            return {
                "kind": "refresh",
                "label": "刷新批次",
                "action": "refresh_all",
                "action_label": ACTION_LABELS["refresh_all"],
                "actions": [
                    {"action": item["action"], "label": item["label"]}
                    for item in REFRESH_STEPS
                ],
                "at": candidate.strftime("%Y-%m-%d %H:%M:%S"),
                "at_unix": int(candidate.timestamp()),
                "hour": h,
                "minute": m,
                "hint": f"下次刷新批次约 {h:02d}:00（一键更新→监控→状态）",
            }
        if h in REFRESH_HOURS and m == CHECK_PRIZE_MINUTE:
            return {
                "kind": "check_prize",
                "label": "中奖深检",
                "action": "check_prize",
                "action_label": ACTION_LABELS["check_prize"],
                "actions": [{"action": "check_prize", "label": ACTION_LABELS["check_prize"]}],
                "at": candidate.strftime("%Y-%m-%d %H:%M:%S"),
                "at_unix": int(candidate.timestamp()),
                "hour": h,
                "minute": m,
                "hint": f"下次中奖深检约 {h:02d}:{m:02d}",
            }
        if h not in REFRESH_HOURS and m in TRIPLE_MINUTES:
            return {
                "kind": "triple",
                "label": "三连参与",
                "action": "participate_triple",
                "action_label": ACTION_LABELS["participate_triple"],
                "actions": [
                    {"action": "participate_triple", "label": ACTION_LABELS["participate_triple"]}
                ],
                "at": candidate.strftime("%Y-%m-%d %H:%M:%S"),
                "at_unix": int(candidate.timestamp()),
                "hour": h,
                "minute": m,
                "hint": f"下次三连参与约 {h:02d}:{m:02d}",
            }
    return {
        "kind": "none",
        "label": "暂无",
        "action": None,
        "action_label": "暂无",
        "actions": [],
        "at": None,
        "at_unix": None,
        "hint": "暂无下一刻度",
    }


auto_scheduler = AutoScheduler()
