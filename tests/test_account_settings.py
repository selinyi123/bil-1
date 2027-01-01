"""共享设置保持兼容，账号独立设置以服务端有效身份为准。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src import account_pool, app_paths
from src.secure_files import private_permissions
from web.app import app

client = TestClient(app)
A, B = 101, 9007199254740993


@pytest.fixture
def pool(isolated_home, monkeypatch):
    monkeypatch.delenv("BILI_COOKIE", raising=False)
    for uid in (A, B):
        account_pool.register_login_cookie(f"DedeUserID={uid}")
    return app_paths.accounts_dir()


@pytest.mark.parametrize("kind,name,field,shared,custom", [
    ("enhance", "participate_enhance.json", "topic", "共享", "乙"),
    ("notify", "notify.json", "keywords", ["共享"], ["乙"]),
])
def test_settings_default_is_shared_and_override_is_guarded_and_removable(pool, kind, name, field, shared, custom):
    api = f"/api/settings/{kind}"
    local = f"{api}?account_uid={B}"
    assert client.put(api, json={field: shared}).status_code == 200
    shared_file = app_paths.config_dir() / name
    original = shared_file.read_bytes()
    assert client.get(api).json()["account_uid"] == str(B)
    assert not client.get(local).json()["has_override"]
    assert client.get(local).json()["config"][field] != shared
    assert not (pool / f"{B}.{name}").exists()
    saved = client.put(local, json={field: custom})
    assert saved.status_code == 200
    assert saved.json()["has_override"]
    assert client.get(local).json()["config"][field] == custom
    assert client.get(api).json()["config"][field] == shared
    assert private_permissions(pool / f"{B}.{name}")
    assert account_pool.set_active(A)
    assert not client.get(api).json()["has_override"]
    for result in (client.get(local), client.put(local, json={field: shared}), client.delete(local)):
        assert result.status_code == 409 and result.json()["error"]["code"] == "ACCOUNT_CHANGED"
    assert account_pool.set_active(B)
    assert client.get(local).json()["config"][field] == custom
    assert client.delete(api).status_code >= 400
    assert client.delete(local).status_code == 200
    assert not (pool / f"{B}.{name}").exists()
    assert not client.get(api).json()["has_override"]
    assert shared_file.read_bytes() == original


def test_notify_placeholders_stay_in_scope_and_account_removal_clears_private_files(pool):
    api = "/api/settings/notify"
    local = f"{api}?account_uid={B}"
    def channel(value):
        return {"channels": {"bark": {"push": value}}}

    assert client.put(api, json=channel("shared-fixture")).status_code == 200
    assert not client.get(local).json()["config"].get("channels")
    assert client.put(local, json=channel("****")).status_code == 400
    assert not (pool / f"{B}.notify.json").exists()
    result = client.put(local, json=channel("local-fixture"))
    assert result.status_code == 200
    for response in (result, client.get(local), client.get(api)):
        assert "fixture" not in response.text
        assert response.json()["config"]["channels"] == channel("****")["channels"]
    assert client.put(local, json=channel("****")).status_code == 200
    saved = pool / f"{B}.notify.json"
    assert json.loads(saved.read_text(encoding="utf-8")) == channel("local-fixture")
    assert client.put(f"/api/settings/enhance?account_uid={B}", json={"topic": "B"}).status_code == 200
    assert account_pool.remove_account(B)
    assert not saved.exists() and not (pool / f"{B}.participate_enhance.json").exists()
    assert client.get(api).json()["config"]["channels"] == channel("****")["channels"]


def test_removal_without_active_marker_still_clears_matching_legacy_cookie(pool):
    app_paths.active_uid_file().unlink()
    assert account_pool.remove_account(B)
    assert not app_paths.cookie_file().exists()
    assert account_pool.get_active_uid() is None


@pytest.mark.parametrize("locked", ["active", "cookies.txt", f"{B}.txt", f"{B}.notify.json"])
def test_failed_account_removal_preserves_the_whole_account(pool, monkeypatch, locked):
    from src.config_files import save_config_json

    save_config_json("notify.json", {"keywords": ["乙"]}, B)
    save_config_json("participate_enhance.json", {"topic": "乙"}, B)
    assert account_pool.set_account_proxy(B, "http://127.0.0.1:8888")
    original = {path: path.read_bytes() for path in [*pool.iterdir(), app_paths.cookie_file()]}
    unlink = Path.unlink

    def fail_one(path, *args, **kwargs):
        if path.name == locked and path in original:
            raise PermissionError
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", fail_one)
        assert not account_pool.remove_account(B)
    assert account_pool.get_active_uid() == B
    assert all(path.read_bytes() == content for path, content in original.items())
    assert account_pool.remove_account(B)
    assert account_pool.list_accounts() == [{"uid": A, "active": False}]


def test_failed_recovery_does_not_reactivate_an_account_without_its_settings(pool, monkeypatch):
    from src.config_files import save_config_json

    save_config_json("notify.json", {"keywords": ["乙"]}, B)
    save_config_json("participate_enhance.json", {"topic": "乙"}, B)
    unlink = Path.unlink

    def fail_late(path, *args, **kwargs):
        if path == pool / f"{B}.participate_enhance.json":
            raise PermissionError
        return unlink(path, *args, **kwargs)

    def no_restore(*args):
        raise PermissionError

    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", fail_late)
        m.setattr(account_pool, "write_bytes_secret", no_restore)
        response = client.delete(f"/api/accounts/{B}")
    assert response.status_code == 500 and "回滚失败" in response.text
    assert account_pool.get_active_uid() is None


def test_settings_roundtrip_masks_channel_urls_and_nonstandard_key_spelling(pool):
    url = f"/api/settings/notify?account_uid={B}"
    channels = {
        "gotify": {"url": "https://example.invalid/path/fixture"},
        "other": {"API-Key": "fixture", "BOT_TOKEN": "fixture", "alias": "visible"},
    }
    saved = client.put(url, json={"channels": channels})
    for response in (saved, client.get(url)):
        assert response.status_code == 200
        assert "fixture" not in response.text
        assert response.json()["config"]["channels"]["other"]["alias"] == "visible"
    assert client.put(url, json=saved.json()["config"]).status_code == 200
    assert json.loads((pool / f"{B}.notify.json").read_text(encoding="utf-8"))["channels"] == channels


@pytest.mark.parametrize("bad", [{"enabled": "false"}, {"channels": {"gotify": []}}, {"keywords": "bad"}])
def test_form_cannot_overwrite_malformed_notification_settings(pool, bad):
    url = f"/api/settings/notify?account_uid={B}"
    assert client.put(url, json=bad).status_code == 400
    path = pool / f"{B}.notify.json"
    original = json.dumps(bad).encode()
    path.write_bytes(original)
    assert client.get(url).status_code >= 400
    assert client.put(url, json={"keywords": []}).status_code >= 400
    assert path.read_bytes() == original


def test_invalid_independent_settings_are_reported_and_recoverable(pool):
    from src.config_health import run_config_health_checks

    broken = {
        "enhance": ("participate_enhance.json", {"action_interval_sec": {"min": 3, "max": 1}}),
        "notify": ("notify.json", {"keywords": "fixture-do-not-echo"}),
    }
    for kind, (name, data) in broken.items():
        path = pool / f"{B}.{name}"
        original = json.dumps(data).encode()
        path.write_bytes(original)
        api = f"/api/settings/{kind}"
        local = f"{api}?account_uid={B}"
        assert client.get(api).json()["has_override"]
        for response in (client.get(local), client.put(local, json={})):
            assert response.status_code >= 400
            assert "fixture-do-not-echo" not in response.text
        assert path.read_bytes() == original
        report = run_config_health_checks()
        assert any(f.code == "settings_invalid" and f.path == str(path) for f in report.findings)
        assert "fixture-do-not-echo" not in str(report)
        assert client.delete(local).status_code == 200
        assert not client.get(api).json()["has_override"]
        assert not any(f.code == "settings_invalid" for f in run_config_health_checks().findings)


def test_bad_settings_cannot_be_mistaken_for_an_empty_file(pool):
    for path, suffix in [(pool / f"{B}.notify.json", f"?account_uid={B}"),
                         (app_paths.config_dir() / "notify.json", "")]:
        path.write_bytes(b'{"unreadable-value"')
        url = "/api/settings/notify" + suffix
        for response in (client.get(url), client.put(url, json={})):
            assert response.status_code >= 400
            assert "unreadable-value" not in response.text
        assert path.read_bytes() == b'{"unreadable-value"'


@pytest.mark.parametrize("action,name", [
    ("participate", "participate_enhance.json"),
    ("participate_triple", "participate_enhance.json"),
    ("check_prize", "notify.json"),
])
def test_broken_override_never_uses_a_different_configuration(pool, action, name, monkeypatch):
    from src.account_context import AccountContext
    from web.actions import run_action

    (pool / f"{A}.{name}").write_bytes(b"{")
    monkeypatch.setattr("web.actions.BilibiliClient", lambda **_: pytest.fail("client should not be opened"))
    with pytest.raises(ValueError, match="无法读取"):
        run_action(action, {}, account_context=AccountContext(uid=A, cookie="", csrf=""))
