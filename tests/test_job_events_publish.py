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
