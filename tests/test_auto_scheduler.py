from __future__ import annotations

import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from web.auto_config import ALLOWED_CLICK_ACTIONS
from web.auto_scheduler import AutoScheduler, CollisionError, _is_hard_failure, _next_slot, _probe_job
from web.job_runner import JobRunner, JobStatus


@contextmanager
def _logged_in(*, llm: bool = False):
    """模拟已登录（可选 LLM 就绪）以通过 /api/jobs 前置政策。"""
    with patch("web.auto_scheduler.get_account_profile", return_value={"logged_in": True}), patch(
        "web.auto_scheduler.resolve_effective_uid", return_value=999001
    ):
        if llm:
            with patch("web.api_errors.is_llm_ready", return_value=True):
                yield
        else:
            yield


def _bind_resolve(runner: MagicMock, status_factory) -> None:
    """让 resolve_job_status 与 get_status 行为一致，供调度等待循环使用。"""

    def resolve(_job_id: int) -> JobStatus:
        value = status_factory()
        return value if isinstance(value, JobStatus) else JobStatus(**value)

    runner.resolve_job_status.side_effect = resolve


def test_scheduler_sanitizes_both_snapshot_and_live_log(monkeypatch, isolated_home):
    from web.auto_scheduler import event_hub

    scheduler = AutoScheduler()
    events = []
    monkeypatch.setattr(event_hub, "publish", lambda name, data: events.append((name, data)))
    marker = "should-not-be-shown"
    message = f"检查失败 api_key={marker}"
    scheduler._status.message = message
    scheduler._log("warn", message)
    snapshot = scheduler.get_status()
    assert events[0][0] == "auto.log"
    assert "检查失败" in snapshot["logs"][-1]["message"]
    assert marker not in str(snapshot) and marker not in str(events)


def test_allowed_actions_are_exactly_the_five_registered() -> None:
    """白名单是调度器能点的全集：新增动作必须在此显式登记，不得靠默认放行。"""
    assert ALLOWED_CLICK_ACTIONS == frozenset(
        {
            "refresh_all",
            "refresh_watch",
            "refresh_status",
            "participate_triple",
            "check_prize",
        }
    )


def test_stop_during_account_probe_prevents_late_dispatch_and_overlapping_restart(monkeypatch):
    runner = MagicMock()
    runner.is_running.return_value = False
    runner.get_status.return_value = JobStatus()
    runner.try_start.return_value = None
    scheduler = AutoScheduler(job_runner=runner)
    entered, release, finished, restarted = (threading.Event() for _ in range(4))
    overlap = []

    def probe(_uid):
        entered.set()
        assert release.wait(5)
        return {"logged_in": True}

    def loop():
        if not entered.is_set():
            try:
                scheduler._run_check_prize_slot("2026-12-26-01-30")
            finally:
                finished.set()
        else:
            overlap.append(not finished.is_set())
            restarted.set()
            scheduler._stop_event.wait(5)

    monkeypatch.setattr(scheduler, "_loop", loop)
    monkeypatch.setattr("web.auto_scheduler.get_account_profile", probe)
    monkeypatch.setattr("web.auto_scheduler.resolve_effective_uid", lambda: 42)
    monkeypatch.setattr("web.app.validate_job_prerequisites", lambda *a: None)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            scheduler.start()
            assert entered.wait(3)
            old_stop = scheduler._stop_event
            stopped = pool.submit(scheduler.stop)
            assert old_stop.wait(3)
            new = pool.submit(scheduler.start)
            release.set()
            assert stopped.result(5)["state"] == "stopped"
            assert new.result(5)["state"] == "running"
            assert restarted.wait(3) and finished.wait(3)
            assert old_stop.is_set() and old_stop is not scheduler._stop_event
            assert overlap == [False]
            assert scheduler.get_status()["message"] == "调度器运行中"
            assert "2026-12-26-01-30" not in scheduler._done_check_prize
            runner.try_start.assert_not_called()
            runner.cancel.assert_not_called()
        finally:
            release.set()
            scheduler.stop()


def test_two_simultaneous_starts_keep_one_loop(monkeypatch):
    scheduler = AutoScheduler(job_runner=MagicMock())
    entered = threading.Event()
    release = threading.Event()
    loops = []

    def pool():
        entered.set()
        assert release.wait(5)
        return []

    def loop():
        loops.append(threading.current_thread())
        scheduler._stop_event.wait(5)

    monkeypatch.setattr(scheduler, "_loop", loop)
    monkeypatch.setattr(scheduler, "_rotation_pool", pool)
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(scheduler.start, rotate_accounts=True)
            assert entered.wait(3)
            second = workers.submit(scheduler.start)
            release.set()
            assert first.result(5)["state"] == "running"
            with pytest.raises(RuntimeError, match="已在运行"):
                second.result(5)
    finally:
        release.set()
        scheduler.stop()
    assert len(loops) == 1 and not loops[0].is_alive()


def test_stop_wakes_waiter_without_cancelling_or_repeating_submitted_job(monkeypatch):
    runner = MagicMock()
    runner.is_running.return_value = False
    runner.get_status.return_value = JobStatus()
    submitted = threading.Event()
    runner.try_start.side_effect = lambda *a, **kw: submitted.set() or 77
    scheduler = AutoScheduler(job_runner=runner)
    slot = "2026-12-26-01-30"
    monkeypatch.setattr(scheduler, "_loop", lambda: scheduler._run_check_prize_slot(slot))
    with _logged_in(llm=True):
        scheduler.start()
        assert submitted.wait(3)
        stopped = scheduler.stop()
    assert stopped["state"] == "stopped"
    assert slot in scheduler._done_check_prize
    runner.try_start.assert_called_once()
    runner.cancel.assert_not_called()


def test_click_rejects_forbidden_action() -> None:
    scheduler = AutoScheduler(job_runner=JobRunner())
    with pytest.raises(ValueError, match="禁止的操作"):
        scheduler._click_and_wait("cancel")


def test_collision_when_runner_already_running() -> None:
    runner = MagicMock()
    runner.is_running.return_value = True
    runner.get_status.return_value.to_dict.return_value = {
        "state": "running",
        "action": "participate_triple",
        "message": "进行中",
    }
    scheduler = AutoScheduler(job_runner=runner)
    with pytest.raises(CollisionError, match="仍有任务在运行"):
        scheduler._click_and_wait("refresh_status")
    runner.try_start.assert_not_called()
    runner.cancel.assert_not_called()


def test_collision_when_try_start_returns_none() -> None:
    runner = MagicMock()
    runner.is_running.return_value = False
    runner.try_start.return_value = None
    scheduler = AutoScheduler(job_runner=runner)
    with _logged_in(llm=True):
        with pytest.raises(CollisionError, match="已有任务正在运行"):
            scheduler._click_and_wait("refresh_all")
    runner.cancel.assert_not_called()


def test_wait_until_terminal_never_calls_cancel() -> None:
    runner = MagicMock()
    runner.is_running.return_value = False
    runner.try_start.return_value = 42
    poll_count = {"n": 0}

    def status_factory() -> JobStatus:
        poll_count["n"] += 1
        if poll_count["n"] < 2:
            return JobStatus(id=42, state="running", action="refresh_status", message="working")
        return JobStatus(id=42, state="success", action="refresh_status", message="done")

    _bind_resolve(runner, status_factory)
    scheduler = AutoScheduler(job_runner=runner)
    with _logged_in():
        scheduler._click_and_wait("refresh_status")
    runner.cancel.assert_not_called()
    # capture_uid=None：未启用轮转时按活跃账号取凭据，与改动前行为一致
    runner.try_start.assert_called_once_with(
        "refresh_status", {}, source="auto", account_uid="999001", capture_uid=None
    )


def test_collision_skips_slot_instead_of_stopping_scheduler() -> None:
    """撞车只跳过本时间槽：不停机、不取消对方任务、下个槽照常。

    旧行为是 CollisionError → fatal 停机，属于"一次失败长期降级"；
    「同一时刻只有一个写者」的正确性现由 src/writer_lock.py 保证。
    """
    runner = MagicMock()
    runner.is_running.return_value = True
    runner.get_status.return_value.to_dict.return_value = {
        "state": "running",
        "action": "refresh_all",
        "message": "busy",
    }
    scheduler = AutoScheduler(job_runner=runner)
    key = "2026-07-17-3"

    scheduler._run_refresh_batch(key)  # 不抛异常

    assert scheduler._status.state != "fatal"
    assert scheduler._status.fatal_error in (None, "")
    assert key in scheduler._done_refresh  # 本槽跳过，不在同一小时内反复重试
    runner.is_running.assert_called_once_with()  # 首步撞车后不能继续后两步
    assert scheduler._status.refresh_batch_key is None
    assert "跳过" in scheduler._status.message
    runner.cancel.assert_not_called()  # 绝不取消对方正在跑的任务


@pytest.mark.parametrize("rotated", [None, 999002])
def test_scheduler_rejects_a_different_uid_after_account_probe(rotated, isolated_home):
    runner = MagicMock()
    runner.is_running.return_value = False
    runner.get_status.return_value = JobStatus()
    runner.try_start.return_value = None
    scheduler = AutoScheduler(job_runner=runner)
    with patch("web.auto_scheduler.get_account_profile", return_value={"logged_in": True, "mid": 999001}), patch(
        "web.auto_scheduler.resolve_effective_uid", return_value=999002
    ):
        result = scheduler._click_and_wait("check_prize", rotate_to_uid=rotated)
    runner.try_start.assert_not_called()
    assert result["skipped"] and "切换" in result["message"]


def test_collision_in_triple_slot_skips_without_stopping() -> None:
    runner = MagicMock()
    runner.is_running.return_value = True
    runner.get_status.return_value.to_dict.return_value = {
        "state": "running",
        "action": "participate",
        "message": "busy",
    }
    scheduler = AutoScheduler(job_runner=runner)
    key = "2026-07-17-03-05"

    scheduler._run_triple_slot(key)

    assert scheduler._status.state != "fatal"
    assert key in scheduler._done_triple
    runner.cancel.assert_not_called()


def test_probe_only_reads_runner_status() -> None:
    runner = MagicMock()
    status = MagicMock()
    status.to_dict.return_value = {
        "id": None,
        "state": "idle",
        "action": "",
        "message": "",
        "label": "",
    }
    runner.get_status.return_value = status
    result = _probe_job(runner)
    assert result["reachable"] is True
    assert result["job_state"] == "idle"
    assert result["job_id"] is None
    runner.get_status.assert_called()
    runner.try_start.assert_not_called()
    runner.cancel.assert_not_called()


def test_soft_failure_for_empty_triple() -> None:
    assert _is_hard_failure(RuntimeError("当前列表没有可参与的未参加活动")) is False
    assert _is_hard_failure(RuntimeError("当前没有可参与的未参加活动，已跳过")) is False
    # 撞车是"资源忙"，不是致命错误：交由调用方跳过本时间槽
    assert _is_hard_failure(CollisionError("撞车")) is False
    assert _is_hard_failure(RuntimeError("请先扫码登录")) is True


def test_click_and_wait_treats_skipped_triple_as_success() -> None:
    runner = MagicMock()
    runner.is_running.return_value = False
    runner.try_start.return_value = 7
    _bind_resolve(
        runner,
        lambda: JobStatus(
            id=7,
            state="success",
            action="participate_triple",
            message="当前没有可参与的未参加活动，已跳过",
            result={"skipped": True, "items": []},
        ),
    )
    scheduler = AutoScheduler(job_runner=runner)
    with _logged_in(llm=True):
        outcome = scheduler._click_and_wait("participate_triple")
    assert outcome["skipped"] is True
    runner.try_start.assert_called_once_with(
        "participate_triple", {"from_auto": True}, source="auto", account_uid="999001", capture_uid=None
    )
    runner.cancel.assert_not_called()


def test_click_and_wait_treats_legacy_empty_triple_error_as_skip() -> None:
    runner = MagicMock()
    runner.is_running.return_value = False
    runner.try_start.return_value = 8
    _bind_resolve(
        runner,
        lambda: JobStatus(
            id=8,
            state="error",
            action="participate_triple",
            message="当前列表没有可参与的未参加活动",
            result=None,
        ),
    )
    scheduler = AutoScheduler(job_runner=runner)
    with _logged_in(llm=True):
        outcome = scheduler._click_and_wait("participate_triple")
    assert outcome["skipped"] is True
    runner.cancel.assert_not_called()


def test_click_and_wait_cancelled_raises(isolated_home: Path) -> None:
    _ = isolated_home
    runner = MagicMock()
    runner.is_running.return_value = False
    runner.try_start.return_value = 9
    _bind_resolve(
        runner,
        lambda: JobStatus(
            id=9,
            state="cancelled",
            action="refresh_status",
            message="任务已取消",
        ),
    )
    scheduler = AutoScheduler(job_runner=runner)
    with _logged_in():
        with pytest.raises(RuntimeError, match="已取消"):
            scheduler._click_and_wait("refresh_status")
    runner.cancel.assert_not_called()


def test_click_and_wait_interrupted_raises(isolated_home: Path) -> None:
    _ = isolated_home
    runner = MagicMock()
    runner.is_running.return_value = False
    runner.try_start.return_value = 10
    _bind_resolve(
        runner,
        lambda: JobStatus(
            id=10,
            state="interrupted",
            action="refresh_status",
            message="进程退出，任务中断",
        ),
    )
    scheduler = AutoScheduler(job_runner=runner)
    with _logged_in():
        with pytest.raises(RuntimeError, match="中断"):
            scheduler._click_and_wait("refresh_status")
    runner.cancel.assert_not_called()


@pytest.mark.parametrize("read_after_jump", [False, True])
def test_resume_publishes_next_slot_without_replaying_a_missed_triple(monkeypatch, isolated_home, read_after_jump):
    import web.auto_scheduler as auto

    now = datetime(2026, 12, 27, 14, 4, 58, tzinfo=auto.CN_TZ)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    runner = MagicMock()
    runner.get_status.return_value = JobStatus()
    scheduler = AutoScheduler(job_runner=runner)
    scheduler._status.state = "running"
    snapshots = []
    ticks = iter([70, 1, 0])

    def wait(seconds):
        nonlocal now
        jump = next(ticks)
        if not jump:
            scheduler._stop_event.set()
            return
        now += timedelta(seconds=jump)
        if read_after_jump:
            assert "14:10" in scheduler.get_status()["next_slot"]["at"]

    def publish(event, data):
        if event == "auto.snapshot":
            snapshots.append(data["next_slot"]["at"])

    monkeypatch.setattr(auto, "datetime", Clock)
    monkeypatch.setattr(auto, "_AUTO_SNAPSHOT_MIN_INTERVAL_SEC", 0)
    monkeypatch.setattr(auto.event_hub, "publish", publish)
    monkeypatch.setattr(scheduler._stop_event, "wait", wait)
    scheduler._loop()
    runner.try_start.assert_not_called()
    assert snapshots == ["2026-12-27 14:05:00", "2026-12-27 14:10:00"]


@pytest.mark.parametrize("attention", ["partial", "incomplete", "unknown"])
def test_refresh_progress_keeps_skipped_and_partial_steps_when_the_next_job_runs(monkeypatch, isolated_home, attention):
    scheduler = AutoScheduler()
    seen = []

    def run_step(action, *, pipeline_index):
        scheduler._set_pipeline(active=True, step_index=pipeline_index, waiting=True)
        steps = scheduler.get_status()["refresh_pipeline"]["steps"]
        seen.append((action, [step["status"] for step in steps]))
        if action == "refresh_watch":
            exc = RuntimeError("部分完成")
            exc.error_kind = "business_partial"
            raise exc
        return {"skipped": action == "refresh_all", "job": {"state": "success", "attention": attention}}

    monkeypatch.setattr(scheduler, "_schedule_auto_snapshot", lambda **kwargs: None)
    monkeypatch.setattr(scheduler, "_click_and_wait", run_step)
    scheduler._run_refresh_batch("2026-12-27-21")
    assert seen == [
        ("refresh_all", ["waiting", "pending", "pending"]),
        ("refresh_watch", ["skipped", "waiting", "pending"]),
        ("refresh_status", ["skipped", "partial", "waiting"]),
    ]
    status = scheduler.get_status()
    assert not status["refresh_pipeline"]["active"]
    assert [s["status"] for s in status["refresh_pipeline"]["steps"]] == ["skipped", "partial", attention]
    assert status["refresh_batch_key"] == "2026-12-27-21"
    assert "跳过" in status["logs"][-1]["message"] and "部分完成" in status["logs"][-1]["message"]


@pytest.mark.parametrize("stop_at", ["complete", "collision", "fatal"])
def test_refresh_snapshot_never_mixes_finished_steps_with_previous_phase(monkeypatch, isolated_home, stop_at):
    scheduler = AutoScheduler()
    scheduler._status.state = "running"
    scheduler._status.refresh_batch_key = "2026-12-27-18"
    snapshots = []

    def run_step(action, *, pipeline_index):
        scheduler._set_phase("等待结束")
        scheduler._set_pipeline(active=True, step_index=pipeline_index, waiting=True)
        if pipeline_index == 1:
            if stop_at == "collision":
                raise CollisionError("busy")
            if stop_at == "fatal":
                raise RuntimeError("等待「监控」超时")
        return {"skipped": False}

    monkeypatch.setattr(scheduler, "_schedule_auto_snapshot", lambda **kw: snapshots.append(scheduler.get_status()))
    monkeypatch.setattr(scheduler, "_click_and_wait", run_step)
    scheduler._run_refresh_batch("2026-12-27-21")
    status = scheduler.get_status()
    if stop_at == "fatal":
        assert status["state"] == "fatal"
        assert all(s["status"] not in {"waiting", "active"} for s in status["refresh_pipeline"]["steps"])
        return
    expected = ["done", "done", "done"] if stop_at == "complete" else ["done", "skipped", "skipped"]
    assert [s["status"] for s in status["refresh_pipeline"]["steps"]] == expected
    assert status["refresh_batch_key"] == "2026-12-27-21"
    finished = [s for s in snapshots if s["refresh_batch_key"] == "2026-12-27-21"]
    assert finished and all(s["current_phase"] == "等待下一刻度" for s in finished)
    assert all(not s["refresh_pipeline"]["active"] for s in finished)


def test_next_slot_before_refresh() -> None:
    now = datetime(2026, 7, 17, 2, 56, tzinfo=timezone(timedelta(hours=8)))
    slot = _next_slot(now)
    assert slot["kind"] == "refresh"
    assert slot["hour"] == 3
    assert slot["action"] == "refresh_all"
    assert slot["action_label"] == "一键更新活动链接"
    assert slot["at_unix"]


def test_next_slot_triple_minute() -> None:
    now = datetime(2026, 7, 17, 2, 50, tzinfo=timezone(timedelta(hours=8)))
    slot = _next_slot(now)
    assert slot["kind"] == "triple"
    assert slot["minute"] == 55
    assert slot["action"] == "participate_triple"
    assert slot["action_label"] == "三连参与"


# ---------- P2 #18：AutoScheduler 统一前置政策（未登录 / LLM 未就绪 → soft 跳过） ----------


def test_auto_skips_refresh_when_not_logged_in() -> None:
    """未登录时调度触发 refresh_all → 跳过本次调度并记日志，不崩溃、不 try_start。"""
    runner = MagicMock()
    runner.is_running.return_value = False
    scheduler = AutoScheduler(job_runner=runner)
    with patch("web.auto_scheduler.get_account_profile", return_value={"logged_in": False}):
        outcome = scheduler._click_and_wait("refresh_all")
    assert outcome["skipped"] is True
    assert "登录" in outcome["message"]
    runner.try_start.assert_not_called()
    runner.cancel.assert_not_called()


def test_auto_skips_when_llm_not_ready() -> None:
    """已登录但 LLM 未就绪时 participate_triple 同样跳过，不崩溃。"""
    runner = MagicMock()
    runner.is_running.return_value = False
    scheduler = AutoScheduler(job_runner=runner)
    with patch("web.auto_scheduler.get_account_profile", return_value={"logged_in": True}):
        with patch("web.api_errors.is_llm_ready", return_value=False):
            outcome = scheduler._click_and_wait("participate_triple")
    assert outcome["skipped"] is True
    runner.try_start.assert_not_called()


# ---------- P2 #19：_is_hard_failure 优先按 error_kind 分类 ----------


def test_hard_failure_by_error_kind() -> None:
    """error_kind 结构化判定：business_partial/cancelled 为 soft，internal/business/network 为 hard。"""
    soft = RuntimeError("三连部分失败")
    soft.error_kind = "business_partial"
    assert _is_hard_failure(soft) is False
    cancelled = RuntimeError("任务已取消")
    cancelled.error_kind = "cancelled"
    assert _is_hard_failure(cancelled) is False
    network = RuntimeError("网络异常")
    network.error_kind = "network"
    assert _is_hard_failure(network) is True
    internal = RuntimeError("内部异常")
    internal.error_kind = "internal"
    assert _is_hard_failure(internal) is True
    business = RuntimeError("全部数据源检查失败")
    business.error_kind = "business"
    assert _is_hard_failure(business) is True
    # 无 error_kind：字符串兜底行为保留
    assert _is_hard_failure(RuntimeError("当前列表没有可参与的未参加活动")) is False
    assert _is_hard_failure(RuntimeError("连接超时")) is True


def test_identity_failure_is_hard() -> None:
    identity = RuntimeError("任务账号身份已变化")
    identity.error_kind = "identity"
    assert _is_hard_failure(identity) is True


def test_click_and_wait_error_attaches_error_kind() -> None:
    """job 终态 error 时 _click_and_wait 抛出的异常携带 error_kind（DB 行兜底）。"""
    runner = MagicMock()
    runner.is_running.return_value = False
    runner.try_start.return_value = 11
    _bind_resolve(
        runner,
        lambda: JobStatus(
            id=11,
            state="error",
            action="refresh_status",
            message="部分活动失败",
            result=None,
        ),
    )
    scheduler = AutoScheduler(job_runner=runner)
    with _logged_in():
        with patch("web.auto_scheduler.get_job", return_value={"error_kind": "business_partial"}):
            with pytest.raises(RuntimeError, match="部分活动失败") as exc_info:
                scheduler._click_and_wait("refresh_status")
    assert getattr(exc_info.value, "error_kind", None) == "business_partial"


def test_triple_slot_partial_failure_is_soft() -> None:
    """business_partial 在三连槽位按 soft 处理（记日志跳过），不致命停机。"""
    runner = MagicMock()
    runner.is_running.return_value = False
    runner.try_start.return_value = 12
    _bind_resolve(
        runner,
        lambda: JobStatus(
            id=12,
            state="error",
            action="participate_triple",
            message="部分活动参与失败",
            result=None,
        ),
    )
    scheduler = AutoScheduler(job_runner=runner)
    with _logged_in(llm=True):
        with patch("web.auto_scheduler.get_job", return_value={"error_kind": "business_partial"}):
            scheduler._run_triple_slot("2026-07-17-03-55")
    assert scheduler.get_status()["state"] != "fatal"
    assert "2026-07-17-03-55" in scheduler._done_triple
