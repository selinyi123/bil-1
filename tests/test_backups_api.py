from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from src.db import SCHEMA_VERSION, db_path
from src.writer_lock import writer_lock
from web.app import app, runner

client = TestClient(app)
API = "/api/backups"


def test_manual_snapshot_and_drill_are_local_and_do_not_require_login(isolated_home):
    folder = db_path().parent / "db-backups"
    assert client.get(API).json() == [] and not folder.exists()
    (isolated_home / "config" / "local.txt").write_text("config-marker", encoding="utf-8")
    with closing(sqlite3.connect(db_path())) as db:
        db.execute("INSERT INTO participations VALUES('123','880000000000000982','已参加',3,'private-source-marker')")
        db.commit()
        made = client.post(API, json={})
        assert made.status_code == 200
        info = made.json()
        assert set(info) == {"id", "kind", "created_at", "size_bytes", "schema_version"}
        assert info["kind"] == "manual" and info["schema_version"] == SCHEMA_VERSION
        assert b"config-marker" not in (folder / (info["id"] + ".db")).read_bytes()
        db.execute("DELETE FROM participations")
        db.commit()
        listing = client.get(API)
        assert listing.json() == [info]
        checked = client.post(API + "/rehearse", json={"backup_id": info["id"]})
        assert checked.status_code == 200
        assert checked.json() == {
            "backup": info, "schema_version": SCHEMA_VERSION, "activities": 0, "jobs": 0, "last_job_id": 0,
            "accounts": [{"uid": "123", "participations": 1, "receipts": 0, "reposts": 0, "legacy_reposts": 0, "follows": 0}],
        }
        assert db.execute("SELECT COUNT(*) FROM participations").fetchone() == (0,)
    diagnostics = client.get("/api/diagnostics/bundle")
    assert diagnostics.status_code == 200 and info["id"] not in diagnostics.text
    for response in made, listing, checked:
        assert "private-source-marker" not in response.text and "config-marker" not in response.text
        assert "binggo.db" not in response.text and str(isolated_home) not in response.text
    assert len(list(folder.iterdir())) == 1


@pytest.mark.parametrize("body", [
    {}, {"backup_id": "../private-marker"}, {"backup_id": "x" * 512}, {"backup_id": "bad", "apply": True},
    {"backup_id": 4}, {"backup_id": "x", "path": "private-marker"},
])
def test_no_arbitrary_paths_or_overwrite_switch(isolated_home, body):
    failed = client.post(API + "/rehearse", json=body)
    assert failed.status_code == 400 and "private-marker" not in failed.text
    assert client.post(API, json={"path": "../private-marker"}).status_code == 400
    assert not (db_path().parent / "db-backups").exists()


@pytest.mark.parametrize("route", [API, API + "/rehearse"])
def test_guards_cover_both_operations(isolated_home, route, monkeypatch):
    assert client.post(route, json={}, headers={"origin": "https://example.invalid"}).status_code == 403
    assert client.get(API, headers={"host": "example.invalid"}).status_code == 403
    with writer_lock(owner="test"):
        assert client.get(API).json() == []
        assert client.post(route, json={}).status_code == 409
    monkeypatch.setattr(runner, "is_running", lambda: True)
    assert client.get(API).json() == []
    assert client.post(route, json={}).status_code == 409
    assert not (db_path().parent / "db-backups").exists()


def test_corrupted_snapshot_is_not_reported_as_restored(isolated_home):
    info = client.post(API).json()
    path = db_path().parent / "db-backups" / (info["id"] + ".db")
    with path.open("r+b") as file:
        file.write(b"private-marker")
    response = client.post(API + "/rehearse", json={"backup_id": info["id"]})
    assert response.status_code == 400 and "校验" in response.json()["error"]["message"]
    assert "private-marker" not in response.text
    path.unlink()
    assert client.post(API + "/rehearse", json={"backup_id": info["id"]}).status_code == 400
    assert client.get(API).json() == []


def test_snapshot_storage_failure_has_no_trace_or_path(isolated_home):
    (db_path().parent / "db-backups").touch()
    for method in (client.get, client.post):
        response = method(API)
        assert response.status_code == 500
        assert response.json()["error"]["code"] == "INTERNAL"
        assert "快照" in response.text and "traceback" not in response.text.lower()
        assert "pytest-" not in response.text
