from __future__ import annotations

import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from web.event_hub import event_hub
from web.job_runner import JobRunner


def _drain(sub, timeout: float = 2.0) -> list:
    deadline = time.time() + timeout
    items = []
    while time.time() < deadline:
        try:
            item = sub.queue.get(timeout=0.05)
        except Exception:
            if items:
                break
            continue
        if item is None:
            break
        items.append(item)
        if any(e.event == "job.terminal" for e in items):
            # 再稍等一点收集尾部
            time.sleep(0.05)
            while True:
                try:
                    items.append(sub.queue.get_nowait())
                except Exception:
                    break
            break
    return items


def test_runner_publishes_created_progress_terminal(isolated_home: Path) -> None:
    _ = isolated_home
    event_hub.reset_for_tests()
    sub = event_hub.subscribe()
    runner = JobRunner()
    done = threading.Event()

    def fake_run_action(action, params, *, on_progress, cancel_event):
        on_progress(step=1, total=2, message="进行中", log_append="line-a")
        on_progress(step=2, total=2, message="完成", log_append="line-b")
        done.set()
        return {"ok": True, "message": "ok", "log": "line-a\nline-b"}

    with patch("web.job_runner.run_action", side_effect=fake_run_action), patch(
        "web.job_runner.resolve_effective_uid", return_value=123456
    ):
        job_id = runner.try_start("refresh_status", account_uid=123456)
        assert job_id is not None
        assert done.wait(timeout=3)

    for _ in range(50):
        if runner.get_status().state != "running":
            break
        time.sleep(0.05)

    events = _drain(sub)
    names = [e.event for e in events]
    assert "job.created" in names
    assert "job.progress" in names
    assert "job.log" in names
    assert "job.terminal" in names
    terminal = [e for e in events if e.event == "job.terminal"][-1]
    assert terminal.data["state"] == "success"
    assert terminal.data["id"] == job_id
    assert terminal.data["account_uid"] == "123456"
    created = [e for e in events if e.event == "job.created"][-1]
    assert created.data["account_uid"] == "123456"
    event_hub.unsubscribe(sub)


@pytest.mark.parametrize(
    "result, ok, attention, kind",
    [
        ({"partial_failure": True}, False, "partial", "business_partial"),
        ({"sources_failed": 1}, True, "partial", None),
        ({"completed": [{"outcome_unknown": True}], "partial_failure": True}, False, "unknown", "business_partial"),
        ({}, False, "error", "business"),
    ],
)
def test_receipt_signals_match_on_stream_current_history_and_restart(isolated_home, result, ok, attention, kind):
    from fastapi.testclient import TestClient
    from web.app import app
    from web.auto_scheduler import _probe_job

    runner = JobRunner()
    sub = event_hub.subscribe()
    try:
        with patch("web.job_runner.run_action", return_value={"ok": ok, "message": "本机样本", "result": result}), patch(
            "web.job_runner.resolve_effective_uid", return_value=123456
        ):
            jid = runner.try_start("refresh_status", account_uid=123456, source="auto")
            assert jid
            runner.wait_until_terminal(jid, timeout_sec=4, initial_delay_sec=0, poll_interval_sec=0.05)
            events = _drain(sub, timeout=4)
        event = next(e.data for e in events if e.event == "job.terminal")
        client = TestClient(app)
        with patch("web.app.runner", runner):
            current = client.get("/api/jobs/current").json()
            recent = client.get("/api/jobs/recent").json()["jobs"][0]
        with patch("web.app.runner", JobRunner()):
            saved = client.get(f"/api/jobs/{jid}").json()
        for receipt in (event, current, recent, saved):
            assert (receipt["id"], receipt["source"], receipt["attention"]) == (jid, "auto", attention)
        for receipt in (event, current, saved):
            assert receipt["error_kind"] == kind
        assert _probe_job(runner)["job_attention"] == attention
    finally:
        event_hub.unsubscribe(sub)


@pytest.mark.parametrize("fault,unknown", [("SQLITE_FULL", False), ("SQLITE_READONLY", False), ("SQLITE_FULL", True)])
def test_receipt_write_failure_never_replays_or_leaves_a_phantom_job(isolated_home, monkeypatch, fault, unknown):
    """限制测试库自己的页数或写权限，平台动作结束后才生效。"""
    from fastapi.testclient import TestClient
    from sqlalchemy import event

    from src.db.engine import get_engine
    from src.job_store import get_job
    from web.app import app

    engine = get_engine()
    runner = JobRunner()
    calls, errors = [], []
    monkeypatch.setattr("web.app.runner", runner)
    monkeypatch.setattr("web.job_runner.resolve_effective_uid", lambda: 123456)

    def constrain(connection, *_):
        if fault == "SQLITE_READONLY":
            connection.execute("PRAGMA query_only=ON")
        else:
            count = connection.execute("PRAGMA page_count").fetchone()[0]
            connection.execute(f"PRAGMA max_page_count={count}")

    def record_error(context):
        errors.append(context.original_exception.sqlite_errorname)

    def action(name, *_args, **_kwargs):
        calls.append(name)
        if len(calls) == 1:
            event.listen(engine, "checkout", constrain)
        result = {"detail": "z" * 32768}
        if unknown and len(calls) == 1:
            result["completed"] = [{"outcome_unknown": True}]
        return {"ok": True, "message": "已更新", "result": result}

    monkeypatch.setattr("web.job_runner.run_action", action)
    client = TestClient(app)
    sub = event_hub.subscribe()
    event.listen(engine, "handle_error", record_error)
    try:
        jid = runner.try_start("refresh_status", account_uid=123456)
        assert jid
        runner.wait_until_terminal(jid, timeout_sec=4, initial_delay_sec=0, poll_interval_sec=0.05)
        terminal = next(item.data for item in _drain(sub) if item.event == "job.terminal")
        assert fault in errors
        recent = client.get("/api/jobs/recent").json()["jobs"][0]
        current = client.get(f"/api/jobs/{jid}").json()
        stored = get_job(jid)
        assert calls == ["refresh_status"]
        assert [r["state"] for r in (terminal, current, recent)] == ["success"] * 3
        expected = "unknown" if unknown else "incomplete"
        assert [r["attention"] for r in (terminal, current, recent)] == [expected] * 3
        assert current["result"]["receipt_incomplete"] and "记录" in current["message"]
        if fault == "SQLITE_FULL":
            assert stored["state"] == "success" and stored["result"]["receipt_incomplete"]
            assert "detail" not in stored["result"]
            assert JobRunner().resolve_job_status(jid).to_dict()["attention"] == expected
        else:
            assert stored["state"] == "running"  # 只读期间不能落盘
    finally:
        event_hub.unsubscribe(sub)
        event.remove(engine, "handle_error", record_error)
        if event.contains(engine, "checkout", constrain):
            event.remove(engine, "checkout", constrain)
        engine.dispose()

    new_id = runner.try_start("refresh_watch", account_uid=123456)
    assert new_id and new_id > jid
    runner.wait_until_terminal(new_id, timeout_sec=4, initial_delay_sec=0, poll_interval_sec=0.05)
    assert calls == ["refresh_status", "refresh_watch"]
    assert get_job(new_id)["state"] == "success"
    assert get_job(jid)["state"] == ("success" if fault == "SQLITE_FULL" else "interrupted")


def test_even_minimal_receipt_retains_unknown_if_steps_do_not_fit(isolated_home):
    import sqlite3

    from src.job_store import finish_job, get_job

    def save(jid, **fields):
        if "actions" in fields["result"]:
            error = sqlite3.OperationalError("full")
            error.sqlite_errorcode = sqlite3.SQLITE_FULL
            raise error
        return finish_job(jid, **fields)

    runner = JobRunner()
    result = {"dynamic_id": "1100000000000000001", "outcome_unknown": True,
              "actions": [{"action": "repost", "ok": False, "extra": {"outcome_unknown": True}}]}
    with (
        patch("web.job_runner.finish_job", side_effect=save) as write,
        patch("web.job_runner.resolve_effective_uid", return_value=42),
        patch("web.job_runner.capture_current_account_context", return_value=object()),
        patch("web.job_runner.run_action", return_value={"ok": False, "result": result}) as perform,
    ):
        jid = runner.try_start("participate", account_uid=42)
        runner.wait_until_terminal(jid, timeout_sec=5, initial_delay_sec=0, poll_interval_sec=0.05)
    perform.assert_called_once()
    assert write.call_count == 3
    assert get_job(jid)["result"] == {"receipt_incomplete": True, "outcome_unknown": True}
    assert runner.get_status().result["actions"] == result["actions"]


@pytest.mark.parametrize("committed", [True, False])
def test_local_write_glitch_preserves_the_receipt_and_never_repeats_the_action(isolated_home, committed):
    from src.job_store import finish_job, get_job

    def save(jid, **fields):
        if write.call_count == 1:
            if committed:
                finish_job(jid, **fields)
            raise OSError("本地写入返回时中断")
        return finish_job(jid, **fields)

    runner = JobRunner()
    with (
        patch("web.job_runner.finish_job", side_effect=save) as write,
        patch("web.job_runner.resolve_effective_uid", return_value=123456),
        patch("web.job_runner.run_action", return_value={"ok": True, "result": {"updated": 1}}) as perform,
    ):
        jid = runner.try_start("refresh_status", account_uid=123456)
        assert jid
        runner.wait_until_terminal(jid, timeout_sec=4, initial_delay_sec=0, poll_interval_sec=0.05)
    perform.assert_called_once()
    assert write.call_count == (1 if committed else 2)
    assert get_job(jid)["result"] == runner.get_status().result == {"updated": 1}
