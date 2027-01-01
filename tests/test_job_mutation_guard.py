"""任务、配置写入只允许一方占用写者锁。"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.writer_lock import WriterLock
from web.app import app, runner
from web.job_runner import JobStatus


def test_busy_guard_covers_every_web_mutation_and_keeps_stop_available(isolated_home):
    client = TestClient(app)
    allowed = {"/api/jobs/cancel", "/api/auto/stop"}
    mutations = [
        (method, path.replace("{uid}", "42").replace("{mid}", "42").replace("{source_id}", "test"))
        for path, methods in app.openapi()["paths"].items() if path not in allowed
        for method in methods if method in {"post", "put", "patch", "delete"}
    ]
    assert ("put", "/api/settings/notify") in mutations and ("post", "/api/logout") in mutations
    with (
        patch.object(runner, "is_running", return_value=True),
        patch.object(runner, "_status", JobStatus(id=7, action="login", state="running")),
        patch.object(runner, "cancel", return_value=True) as cancel,
        patch("web.app.auto_scheduler.stop", return_value={}) as stop,
        patch("web.app.auto_scheduler.start", return_value={}),
        patch("web.app.clear_login_cookie") as logout,
        patch("web.app.get_account_profile", return_value={}),
    ):
        assert client.get("/api/jobs/current").status_code == 200
        assert client.post("/api/jobs/cancel").status_code == 200
        assert client.post("/api/auto/stop").status_code == 200
        cancel.assert_called_once()
        stop.assert_called_once()
        for method, path in mutations:
            response = client.request(method, path, json={})
            assert response.status_code == 409, (method, path, response.status_code)
            assert response.json()["error"]["code"] == "JOB_BUSY"
        logout.assert_not_called()
        assert client.put("/api/settings/notify", json={}, headers={"origin": "https://example.invalid"}).status_code == 403


def test_mutation_and_new_jobs_are_mutually_exclusive_until_write_finishes(isolated_home):
    entered = threading.Event()
    release = threading.Event()

    def save(*args):
        entered.set()
        assert release.wait(5)

    client = TestClient(app)
    with ThreadPoolExecutor(max_workers=1) as pool, patch("src.config_files.save_config_json", save):
        future = pool.submit(client.put, "/api/settings/notify", json={"keywords": ["中奖"]})
        try:
            assert entered.wait(5)
            contender = WriterLock(owner="test-job")
            try:
                assert not contender.acquire()
            finally:
                contender.release()
            assert client.post("/api/logout").status_code == 409
        finally:
            release.set()
        assert future.result(timeout=5).status_code == 200
    # 成功和参数校验失败都必须释放写者锁。
    assert client.put("/api/settings/notify", json={"keywords": 1}).status_code == 400
    assert client.put("/api/settings/notify", json={"keywords": []}).status_code == 200
