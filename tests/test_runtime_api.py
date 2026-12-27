from __future__ import annotations

import os

from fastapi.testclient import TestClient

from web.app import app

client = TestClient(app)


def test_runtime_reports_bad_encoding_without_hiding_other_settings(isolated_home, monkeypatch):
    from src.llm_settings import get_llm_settings_public

    monkeypatch.delenv("BILI_COOKIE", raising=False)
    for name in ("cookies.txt", "llm.env"):
        (isolated_home / "config" / name).write_bytes(b"do-not-echo\xff")
    response = client.get("/api/runtime")
    assert response.status_code == 200
    assert "do-not-echo" not in response.text
    assert {"cookie_unreadable", "llm_env_unreadable"} <= {f["code"] for f in response.json()["findings"]}
    assert client.get("/api/account").json()["logged_in"] is False
    assert get_llm_settings_public()["configured"] is False
    assert client.get("/api/settings?include_setup=false").status_code == 200


def test_runtime_api_ok() -> None:
    from src.app_paths import __version__

    resp = client.get("/api/runtime")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["service"] == "binggo" and data["pid"] == os.getpid()
    assert data["version"] == __version__
    assert data["platform"] in {"windows", "macos", "linux", "unknown"}
    assert data["runtime"] in {"dev", "installed", "portable"}
    assert data["data_dir"]
    assert data["bind_host"] == "127.0.0.1"
    assert isinstance(data["findings"], list)
