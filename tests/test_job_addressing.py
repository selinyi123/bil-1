"""同一动作连续启动不能改变前一位调用方所见的任务。"""
import asyncio
import threading
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from src.job_store import finish_job, insert_running_job
from web.app import app, runner
from web.job_runner import JobStatus


def _job(state="success", **result):
    jid = insert_running_job(action="refresh_all", label="更新", source="auto",
                             account_uid=42, params={"private": "private-in-params"})
    finish_job(jid, state=state, message="已结束", log_summary="SESSDATA=private-in-log",
               result={"token": "private-in-result", "bot_token": "private-in-bot", **result})
    return jid


def test_start_and_fetch_remain_bound_after_next_start(isolated_home, monkeypatch):
    first = _job()
    monkeypatch.setattr(runner, "_status", JobStatus(id=first + 1, action="refresh_all", state="running"))
    client = TestClient(app)
    with (
        patch("web.app.get_account_profile", return_value={"logged_in": True}),
        patch("web.api_errors.is_llm_ready", return_value=True),
        patch("web.app.resolve_effective_uid", return_value=42),
        patch.object(runner, "is_running", return_value=False),
        patch.object(runner, "try_start", return_value=first),
    ):
        response = client.post("/api/jobs", json={"action": "refresh_all"})
    assert response.json()["job"]["id"] == first
    saved = client.get(f"/api/jobs/{first}")
    assert saved.json()["state"] == "success" and saved.json()["account_uid"] == "42"
    assert "private-in-" not in saved.text + response.text
    assert client.get("/api/jobs/current").json()["id"] == first + 1
    assert client.get("/api/jobs/999").status_code == 404
    assert client.get("/api/jobs/99999999999999999999999999").status_code == 400


@pytest.mark.parametrize("profile, tab", [(42, None), (43, "42")])
def test_account_change_since_profile_or_page_load_prevents_start(isolated_home, profile, tab):
    request = {"action": "clear_follows", "params": {"dry_run": False}}
    if tab is not None:
        request["expected_uid"] = tab
    with (
        patch("web.app.get_account_profile", return_value={"logged_in": True, "mid": profile}),
        patch("web.api_errors.is_llm_ready", return_value=True),
        patch("web.app.resolve_effective_uid", return_value=43),
        patch.object(runner, "try_start", return_value=None) as start,
    ):
        response = TestClient(app).post("/api/jobs", json=request)
    start.assert_not_called()
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "ACCOUNT_CHANGED"


def test_matching_large_uid_is_only_a_precondition(isolated_home):
    uid = 9007199254740993
    with (
        patch("web.app.get_account_profile", return_value={"logged_in": True, "mid": uid}),
        patch("web.api_errors.is_llm_ready", return_value=True),
        patch("web.app.resolve_effective_uid", return_value=uid),
        patch.object(runner, "try_start", return_value=None) as start,
    ):
        response = TestClient(app).post("/api/jobs", json={"action": "refresh_status", "expected_uid": str(uid)})
    start.assert_called_once_with("refresh_status", {}, source="ui", account_uid=str(uid))
    assert response.json()["error"]["code"] == "JOB_BUSY"


@pytest.mark.parametrize("ids", [[], ["x"], ["1" * 19] * 2, [str(n) * 18 for n in range(1, 5)]])
def test_invalid_expected_candidates_never_start_a_job(isolated_home, ids):
    with (
        patch("web.app.get_account_profile", return_value={"logged_in": True, "mid": 42}),
        patch("web.api_errors.is_llm_ready", return_value=True),
        patch("web.app.resolve_effective_uid", return_value=42),
        patch.object(runner, "try_start", return_value=None) as start,
    ):
        response = TestClient(app).post("/api/jobs", json={
            "action": "participate_triple", "params": {"expected_dynamic_ids": ids},
        })
    assert response.status_code == 400
    start.assert_not_called()


def test_recovery_cannot_interrupt_another_writer(isolated_home):
    from src.job_store import get_job
    from src.writer_lock import writer_lock
    from web.job_runner import JobRunner

    other = JobRunner()
    with writer_lock(owner="web:live"):
        job_id = insert_running_job(action="refresh_status", label="刷新", source="ui", params={})
        other.recover_on_startup()
        assert get_job(job_id)["state"] == "running"
        assert not other.is_running()
    other.recover_on_startup()
    assert get_job(job_id)["state"] == "interrupted"
    assert other.get_status().id == job_id


def test_expired_receipt_cannot_cancel_a_new_job_after_a_week_away(isolated_home, monkeypatch):
    from src.db.engine import reset_engine_for_tests
    from src.db.schema import init_db
    from src.job_store import get_job
    from web.job_runner import JobRunner

    old = insert_running_job(action="login", label="旧登录", source="ui", params={}, now=1)
    finish_job(old, state="success", message="完成", log_summary="旧记录", finished_at=2)
    JobRunner().recover_on_startup()
    assert get_job(old) is None
    reset_engine_for_tests()
    init_db()
    new = insert_running_job(action="login", label="新登录", source="ui", params={})
    monkeypatch.setattr(runner, "_status", JobStatus(id=new, action="login", label="新登录", state="running"))
    cancel = threading.Event()
    monkeypatch.setattr(runner, "_cancel_event", cancel)
    client = TestClient(app)
    response = client.post(f"/api/jobs/cancel?job_id={old}")
    assert (new > old, response.status_code, cancel.is_set()) == (True, 409, False)
    assert client.get(f"/api/jobs/{old}").status_code == 404
    assert client.get(f"/api/jobs/{new}").json()["label"] == "新登录"


def test_cancel_and_qr_are_bound_to_running_login(isolated_home, monkeypatch):
    current = JobStatus(id=22, action="login", state="running")
    monkeypatch.setattr(runner, "_status", current)
    cancel = threading.Event()
    monkeypatch.setattr(runner, "_cancel_event", cancel)
    qr = isolated_home / "data" / "qr.png"
    qr.write_bytes(b"mock")
    monkeypatch.setattr("web.app.QR_IMAGE_PATH", qr)
    client = TestClient(app)
    assert client.post("/api/jobs/cancel?job_id=21").status_code == 409
    assert not cancel.is_set()
    assert client.get("/api/login/qrcode?job_id=22").status_code == 404
    current.result = {"qrcode_refreshed_at": 123}
    assert client.get("/api/login/qrcode?job_id=21").status_code == 404
    assert client.get("/api/login/qrcode?job_id=22").content == b"mock"
    assert client.post("/api/jobs/cancel?job_id=22").json()["job"]["id"] == 22
    assert cancel.is_set()


def test_history_returns_bounded_summaries_without_logs_or_inputs(isolated_home):
    ids = [_job(), _job(sources_failed=1), _job("error", completed=[{"outcome_unknown": True}]),
           _job(partial=True), _job("interrupted"), _job("cancelled")]
    client = TestClient(app)
    response = client.get("/api/jobs/recent?limit=5")
    assert response.status_code == 200
    rows = response.json()["jobs"]
    assert [item["id"] for item in rows] == ids[:0:-1]
    assert [item["attention"] for item in rows] == ["", "interrupted", "partial", "unknown", "partial"]
    assert not ({"params", "result", "log", "log_summary"} & set(rows[0]))
    assert "private-in-" not in response.text
    assert client.get("/api/jobs/recent?limit=5000").status_code == 400


def test_history_retains_warning_signals_even_when_a_large_result_is_trimmed(isolated_home):
    from src.job_store import RESULT_JSON_MAX_BYTES

    large = "x" * RESULT_JSON_MAX_BYTES
    unknown = _job("error", completed=[{"outcome_unknown": True}], detail=large)
    partial = _job(sources_failed=1, sources=[
        {"source_id": "DS-2", "error": large}, {"source_id": "DS-3", "saved": True},
    ])
    _job("error", sources_failed=3)
    _job(ack_failed=1)
    _job(delivery_unconfirmed=True)
    _job(partial=True, dm_incomplete=1)
    client = TestClient(app)
    rows = client.get("/api/jobs/recent").json()["jobs"]
    assert [j["attention"] for j in rows] == ["partial", "partial", "partial", "error", "partial", "unknown"]
    assert client.get(f"/api/jobs/{unknown}").json()["result"]["outcome_unknown"] is True
    result = client.get(f"/api/jobs/{partial}").json()["result"]
    assert result["_truncated"] and result["failed_source_ids"] == ["DS-2"]
    assert large not in str(result)


def test_mcp_loopback_bypasses_environment_proxy_and_rejects_redirects(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "mcp"))
    from binggo_mcp.client import BinggoApiError, BinggoClient

    proxied = []

    async def serve(reader, writer):
        request = await reader.readuntil(b"\r\n\r\n")
        if request.startswith(b"GET http://"):
            proxied.append(True)
        status = b"307 Temporary Redirect" if b"qrcode" in request else b"200 OK"
        writer.write(b"HTTP/1.1 " + status + b"\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async def exercise():
        async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
            async with await asyncio.start_server(serve, "127.0.0.1", 0) as proxy:
                def url(s):
                    return f"http://127.0.0.1:{s.sockets[0].getsockname()[1]}"

                monkeypatch.setenv("HTTP_PROXY", url(proxy))
                monkeypatch.setenv("http_proxy", url(proxy))
                monkeypatch.setenv("NO_PROXY", "")
                monkeypatch.setenv("no_proxy", "")
                client = BinggoClient(url(server), timeout=2)
                try:
                    assert await client.get_json("/api/jobs/1") == {}
                    assert not proxied
                    with pytest.raises(BinggoApiError):
                        await client.get_bytes("/api/login/qrcode")
                finally:
                    await client.aclose()

    asyncio.run(exercise())


def test_mcp_uses_exact_id_and_fails_closed_on_mismatched_reply(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "mcp"))
    from binggo_mcp import jobs

    client = AsyncMock()
    active = {"id": 10, "state": "running", "action": "refresh_all"}
    client.post_json.return_value = {"job": active}
    calls = []

    async def get(path):
        calls.append(path)
        if len(calls) == 1:
            return {"state": "idle"}
        return dict(active, id=10 if path == "/api/jobs/10" else 11, state="success")

    client.get_json.side_effect = get
    result = asyncio.run(jobs.run_job_to_terminal(client, "refresh_all"))
    assert result["job"]["id"] == 10
    assert calls == ["/api/jobs/current", "/api/jobs/10"]
    with pytest.raises(jobs.BinggoApiError):
        asyncio.run(jobs.wait_job_terminal(client, expected_job_id=25, timeout_sec=0))


def test_mcp_binds_login_qr_and_cancellation(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "mcp"))
    from binggo_mcp import jobs

    client = AsyncMock()
    job = {"id": 21, "action": "login", "state": "running", "result": {"qrcode_refreshed_at": 123}}
    client.get_json.side_effect = [{"state": "idle"}, job, job, dict(job, id=22)]
    client.post_json.return_value = {"job": job}
    client.get_bytes.return_value = b"mock"
    assert asyncio.run(jobs.start_login_until_qrcode(client)) == (job, b"mock")
    client.get_bytes.assert_awaited_once_with("/api/login/qrcode", params={"job_id": 21})
    asyncio.run(jobs.cancel_login_only(client, 21))
    client.request.assert_awaited_once_with("POST", "/api/jobs/cancel", params={"job_id": 21})
    with pytest.raises(jobs.BinggoApiError):
        asyncio.run(jobs.cancel_login_only(client, 21))
    assert client.request.await_count == 1
