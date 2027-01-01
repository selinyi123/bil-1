"""从设置、消息 API 到任务结果和已读请求，平台与通知均在本地模拟。"""
from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from src import draw_check
from src.message_api import FETCH_SESSION_MSGS_URL, GET_SESSIONS_URL, UPDATE_ACK_URL
from web.actions import run_action
from web.app import app


class Inbox:
    def __init__(self):
        self.at = []
        self.sessions = []
        self.messages = {}
        self.failures = set()
        self.marked = []
        self.sent = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def dm(self, unread, *, uid=9):
        self.sessions.append({"talker_id": uid, "unread_count": unread, "last_msg_seqno": unread})
        self.messages[uid] = [
            {"msg_seqno": seq, "sender_uid": uid, "content": {"content": f"中奖编号{seq}号"}}
            for seq in range(unread, 0, -1)
        ]

    def request_json(self, url, *, params, **_):
        if url == GET_SESSIONS_URL:
            name = "dm"
            data = {"session_list": self.sessions}
        elif url == FETCH_SESSION_MSGS_URL:
            name = params["talker_id"]
            data = {"messages": self.messages[name][:params["size"]]}
        else:
            name = url.rsplit("/", 1)[-1]
            data = {"items": self.at if name == "at" else []}
        if name in self.failures:
            raise httpx.ReadTimeout("不应泄露到结果中的地址")
        return {"code": 0, "data": data}

    def post_form(self, url, params, **_):
        assert url == UPDATE_ACK_URL
        self.marked.append((params["talker_id"], params["ack_seqno"]))
        return {"code": 0}


@pytest.fixture
def inbox(isolated_home, monkeypatch):
    inbox = Inbox()
    monkeypatch.setattr("web.actions.BilibiliClient", lambda **kwargs: inbox)
    monkeypatch.setattr(draw_check, "send_notify",
                        lambda title, desp, **_: inbox.sent.append(desp) or {"sent": ["sct"]})
    return inbox


def test_rotated_prize_check_freezes_its_own_keywords_and_delivery_channels(isolated_home, monkeypatch):
    from src import notify
    from src.account_context import AccountContext
    from src.config_files import save_config_json

    context = AccountContext(uid=202, cookie="", csrf="")
    monkeypatch.setattr("web.app.resolve_effective_uid", lambda: 101)
    box = Inbox()
    box.at = [{"item": {"source_content": "仅限乙的提醒"}}]
    save_config_json("notify.json", {"keywords": ["仅限甲"], "channels": {"mock": {"name": "共享"}}})
    save_config_json("notify.json", {"keywords": ["仅限乙"], "channels": {"mock": {"name": "乙"}}}, 202)
    delivered = []
    monkeypatch.setattr(notify, "_CHANNEL_HANDLERS", {"mock": lambda cfg, *_: delivered.append(cfg["name"]) or "mock"})
    monkeypatch.setattr("web.actions.BilibiliClient", lambda **kwargs: box)
    original = box.request_json

    def replace_file(*args, **kwargs):
        save_config_json("notify.json", {"keywords": [], "channels": {"mock": {"name": "新配置"}}}, 202)
        return original(*args, **kwargs)

    monkeypatch.setattr(box, "request_json", replace_file)
    result = run_action("check_prize", account_context=context)
    assert result["result"]["total"] == 1
    assert delivered == ["乙"]
    assert run_action("check_prize", account_context=context)["result"]["total"] == 0
    assert delivered == ["乙"]


def test_saved_keywords_override_defaults_and_can_disable_detection(inbox):
    client = TestClient(app)
    url = "/api/settings/notify"
    assert client.get(url).json()["config"]["keywords"] == draw_check.DEFAULT_KEYWORDS
    inbox.at = [{"item": {"source_content": text}} for text in ("海盐编号", "中奖已取消", "中奖了")]
    for patterns, count in [(["海盐编号", "中奖", "~取消"], 2), ([], 0), (["海盐编号"], 1), (None, 2)]:
        saved = client.put(url, json={"keywords": patterns})
        assert saved.status_code == 200
        job = run_action("check_prize", {"push": False})
        assert job["ok"] and job["result"]["total"] == count
        if count:
            assert "未启用推送" in job["message"] and "未送达" not in job["message"]
    assert not inbox.sent and not inbox.marked


@pytest.mark.parametrize("keywords", ["中奖", ["有效", 1], {"规则": "无效"}])
def test_invalid_keyword_payload_rejected_without_replacing_previous(inbox, keywords):
    client = TestClient(app)
    url = "/api/settings/notify"
    assert client.put(url, json={"keywords": ["原规则"]}).status_code == 200
    assert client.put(url, json={"keywords": keywords}).status_code == 400
    assert client.get(url).json()["config"]["keywords"] == ["原规则"]


def test_all_failed_partial_and_no_hits_are_distinct(inbox):
    inbox.failures = {"at", "reply", "dm"}
    failed = run_action("check_prize")
    assert not failed["ok"] and "全部" in failed["message"]
    assert set(failed["result"]["failed_sources"]) == inbox.failures
    assert "不应泄露" not in str(failed)
    inbox.failures = {"reply"}
    partial = run_action("check_prize")
    assert partial["ok"] and partial["result"]["partial"]
    assert "回复" in partial["message"] and "部分" in partial["message"]
    inbox.failures.clear()
    empty = run_action("check_prize")
    assert empty["ok"] and not empty["result"]["partial"]
    assert empty["result"]["total"] == 0 and not inbox.sent


def test_at_only_does_not_claim_failed_dm_ack(inbox):
    inbox.at = [{"item": {"source_content": "恭喜中奖"}}]
    job = run_action("check_prize")
    assert job["result"]["delivered"] and not job["result"]["ack_required"]
    assert "标记" not in job["message"] and not inbox.marked


@pytest.mark.parametrize("unread", [10, 11, 20, 21])
def test_unread_window_never_exceeds_notification(inbox, unread):
    inbox.dm(unread)
    job = run_action("check_prize")
    assert job["result"]["total"] == min(20, unread)
    assert all(f"中奖编号{i}号" in inbox.sent[0] for i in range(unread, max(0, unread - 20), -1))
    assert inbox.marked == ([(9, unread)] if unread <= 20 else [])
    assert job["result"]["partial"] == (unread > 20)
    if unread > 20:
        assert "保留未读" in job["message"] and "标记已读失败" not in job["message"]


@pytest.mark.parametrize("problem", ["short", "missing", "gap", "newer", "outgoing", "failed", "invalid"])
def test_only_complete_dm_sessions_can_be_marked(inbox, problem):
    inbox.dm(3)
    inbox.dm(1, uid=10)
    if problem == "short":
        inbox.messages[9].pop()
    elif problem == "missing":
        inbox.sessions[0].pop("last_msg_seqno")
    elif problem == "gap":
        inbox.messages[9][1]["msg_seqno"] = 1
    elif problem == "newer":
        inbox.messages[9][0]["msg_seqno"] = 4
    elif problem == "outgoing":
        inbox.messages[9][1]["sender_uid"] = 42
    elif problem == "failed":
        inbox.failures = {9}
    else:
        inbox.sessions[0]["last_msg_seqno"] = "无效"
    job = run_action("check_prize")
    assert job["ok"] and job["result"]["partial"]
    assert job["result"]["dm_incomplete"] == 1 and "保留未读" in job["message"]
    assert inbox.marked == [(10, 1)]


def test_malformed_success_payloads_do_not_look_like_empty_inbox(inbox):
    inbox.request_json = lambda *a, **kw: {"code": 0, "data": {"invalid": []}}
    assert not run_action("check_prize")["ok"]
