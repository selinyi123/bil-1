"""Job helpers: start actions and wait until terminal (G2)."""

from __future__ import annotations

import asyncio
from typing import Any

from binggo_mcp.client import BinggoApiError, BinggoClient, is_terminal_job_state

POLL_INTERVAL_SEC = 1.0
JOB_WAIT_TIMEOUT_SEC = 3600.0
QR_READY_TIMEOUT_SEC = 90.0


async def get_current_job(client: BinggoClient) -> dict[str, Any]:
    data = await client.get_json("/api/jobs/current")
    return data if isinstance(data, dict) else {}


async def wait_until_idle_or_terminal(
    client: BinggoClient,
    *,
    timeout_sec: float = JOB_WAIT_TIMEOUT_SEC,
) -> dict[str, Any]:
    """If a job is already running (e.g. from UI), wait until it finishes."""
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout_sec
    while True:
        job = await get_current_job(client)
        state = str(job.get("state") or "idle")
        if state != "running":
            return job
        if loop.time() >= deadline:
            raise BinggoApiError(
                f"等待已有任务结束超时（当前 action={job.get('action') or '—'}）。"
            )
        await asyncio.sleep(POLL_INTERVAL_SEC)


async def start_job(
    client: BinggoClient,
    action: str,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"action": action}
    if params:
        body["params"] = params
    data = await client.post_json("/api/jobs", json_body=body)
    return data if isinstance(data, dict) else {"ok": True, "job": data}


def _job_id(job: Any) -> int:
    value = job.get("id") if isinstance(job, dict) else None
    if type(value) is not int or value <= 0:
        raise BinggoApiError("任务缺少有效编号，无法安全跟踪。")
    return value


async def get_job(client: BinggoClient, job_id: int | None = None) -> dict[str, Any]:
    if job_id is None:
        return await get_current_job(client)
    data = await client.get_json(f"/api/jobs/{job_id}")
    if not isinstance(data, dict) or _job_id(data) != job_id:
        raise BinggoApiError("响应任务编号不匹配。")
    return data


async def wait_job_terminal(
    client: BinggoClient,
    *,
    expected_job_id: int,
    timeout_sec: float = JOB_WAIT_TIMEOUT_SEC,
) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_sec
    while True:
        job = await get_job(client, expected_job_id)
        state = str(job.get("state") or "")
        if is_terminal_job_state(state):
            return job
        if loop.time() >= deadline:
            raise BinggoApiError(f"等待任务 #{expected_job_id} 结束超时（{state}）。")
        await asyncio.sleep(POLL_INTERVAL_SEC)


async def run_job_to_terminal(
    client: BinggoClient,
    action: str,
    params: dict[str, Any] | None = None,
    *,
    timeout_sec: float = JOB_WAIT_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Wait for any prior job, start action, wait until this job reaches a terminal state."""
    await wait_until_idle_or_terminal(client, timeout_sec=timeout_sec)
    started = await start_job(client, action, params)
    job = started.get("job") if isinstance(started.get("job"), dict) else {}
    job_id = _job_id(job)
    if job.get("action") != action:
        raise BinggoApiError("启动回执的任务类型不匹配。")
    if is_terminal_job_state(str(job.get("state") or "")):
        return {"ok": True, "job": job, "started": started}
    final = await wait_job_terminal(client, expected_job_id=job_id, timeout_sec=timeout_sec)
    return {"ok": True, "job": final, "started": started}


async def login_qr(client: BinggoClient, job: dict[str, Any]) -> bytes:
    if job.get("action") != "login" or job.get("state") != "running":
        raise BinggoApiError("当前没有进行中的扫码登录。")
    return await client.get_bytes("/api/login/qrcode", params={"job_id": _job_id(job)})


async def start_login_until_qrcode(
    client: BinggoClient,
    *,
    timeout_sec: float = QR_READY_TIMEOUT_SEC,
) -> tuple[dict[str, Any], bytes]:
    """
    Login exception to G2: return as soon as QR image is available so the user can scan.
    The login job keeps running on the server; observe with job_get.
    """
    await wait_until_idle_or_terminal(client)
    started = await start_job(client, "login")
    job_id = _job_id(started.get("job"))
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout_sec
    last: dict[str, Any] = {}
    while True:
        last = await get_job(client, job_id)
        state = str(last.get("state") or "")
        if is_terminal_job_state(state):
            raise BinggoApiError(
                f"登录在二维码就绪前已结束：state={state}, message={last.get('message') or ''}"
            )
        if (last.get("result") or {}).get("qrcode_refreshed_at"):
            try:
                png = await login_qr(client, last)
                if png:
                    return last, png
            except BinggoApiError:
                pass
        if loop.time() >= deadline:
            raise BinggoApiError("等待登录二维码超时。")
        await asyncio.sleep(POLL_INTERVAL_SEC)


async def cancel_login_only(client: BinggoClient, job_id: int | None = None) -> dict[str, Any]:
    job = await get_current_job(client)
    if (job.get("state") != "running" or job.get("action") != "login" or
            (job_id is not None and _job_id(job) != job_id)):
        raise BinggoApiError("指定扫码登录已结束，不能取消其他任务。")
    data = await client.request("POST", "/api/jobs/cancel", params={"job_id": _job_id(job)})
    return data if isinstance(data, dict) else {"ok": True, "job": data}
