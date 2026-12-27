from __future__ import annotations

import asyncio
import threading

from fastapi.testclient import TestClient

from web.app import app
from web.event_hub import event_hub
from web.job_runner import JobStatus
from web.sse import format_sse, iter_sse_frames
from unittest.mock import patch


def test_format_sse_is_single_line_data() -> None:
    raw = format_sse("job.progress", {"id": 1, "message": "a\nb"}, event_id=9).decode("utf-8")
    assert "id: 9\n" in raw
    assert "event: job.progress\n" in raw
    assert raw.endswith("\n\n")
    data_line = [line for line in raw.split("\n") if line.startswith("data: ")][0]
    assert "\n" not in data_line[6:]


def test_iter_sse_frames_emits_snapshots_then_events() -> None:
    asyncio.run(_exercise_frames())


async def _exercise_frames() -> None:
    hub = event_hub
    hub.reset_for_tests()

    def snapshot():
        hub.publish("job.terminal", {"id": 1, "state": "success"})
        return {"id": 1, "state": "running"}

    frames = iter_sse_frames(
        hub=hub,
        job_snapshot=snapshot,
        auto_snapshot=lambda: {"state": "idle", "logs": []},
        heartbeat_interval_sec=3600,
    )
    first = (await anext(frames)).decode("utf-8")
    second = (await anext(frames)).decode("utf-8")
    assert "event: job.snapshot" in first
    assert "event: auto.snapshot" in second
    assert b"job.terminal" in await asyncio.wait_for(anext(frames), timeout=1)

    def _publish_soon() -> None:
        hub.publish("job.created", {"id": 2, "action": "login", "source": "ui", "label": "扫码登录"})

    threading.Timer(0.05, _publish_soon).start()
    third = (await asyncio.wait_for(anext(frames), timeout=1)).decode("utf-8")
    assert "event: job.created" in third
    await frames.aclose()
    assert not hub._subs


def test_sse_idle_heartbeat_and_cancel_release_subscriber() -> None:
    async def check():
        event_hub.reset_for_tests()
        frames = iter_sse_frames(heartbeat_interval_sec=0.05)
        assert b"heartbeat" in await asyncio.wait_for(anext(frames), 1)
        pending = asyncio.create_task(anext(frames))
        await asyncio.sleep(0)
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        assert not event_hub._subs

    asyncio.run(check())


def test_api_events_content_type() -> None:
    event_hub.reset_for_tests()
    client = TestClient(app)

    def finite_frames(**kwargs):
        yield format_sse("job.snapshot", {"id": None, "state": "idle"}, event_id=1)
        return

    with patch("web.app.runner.get_status", return_value=JobStatus()), patch(
        "web.app.auto_scheduler.get_status",
        return_value={"state": "idle", "logs": []},
    ), patch("web.sse.iter_sse_frames", side_effect=finite_frames):
        response = client.get("/api/events")
        assert response.status_code == 200
        assert "text/event-stream" in response.headers.get("content-type", "")
        assert "job.snapshot" in response.text
