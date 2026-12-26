"""从参与入口到台账和清理预演，仅用模拟平台。"""
from __future__ import annotations

import json
import time

import httpx
import pytest

from src import lottery_actions as actions
from src.account_context import AccountContext
from src.bilibili_client import WriteOutcomeUnknown
from src.clear_follows import clear_follows
from src.config_files import save_config_json
from src.db.models import ParticipationActionRow
from src.db.session import session_scope
from src.lottery_api import DYNAMIC_DETAIL_URL, LOTTERY_NOTICE_URL
from src.participation import RESERVE_CLICK_URL, participate_activity
from src.participation_log import load_action_entries_for_uid
from src.participation_store import load_participations_for_uid

SOURCE = "101010101010101010"
FORWARD = "202020202020202020"


class Platform:
    login_uid = 42
    account_context = AccountContext(uid=login_uid, cookie="", csrf="")

    def __init__(self):
        self.writes = []
        self.relation = {"code": 0, "data": {"attribute": 2}}
        self.follow_code = 0
        self.favorite = True
        self.like = True
        self.notice = {"lottery_id": 1, "reposted": False}
        self.replies = {"code": 0, "data": {"replies": [], "cursor": {"is_end": True}}}
        self.repost = {"code": 0, "data": {"dynamic_id_str": FORWARD}}
        self.comment = {"code": 0}
        self.reserve = {"rid": 10, "button": {"status": 1}}
        self.reserve_reply = {"code": 0, "data": {"final_btn_status": 2}}

    def require_login(self):
        return "", self.login_uid

    def get_json(self, url, *args, **kwargs):
        if url == DYNAMIC_DETAIL_URL:
            modules = {
                "module_author": {"mid": 88},
                "module_stat": {"like": {"status": self.like}, "favorite": {}},
                "module_dynamic": {"additional": {"reserve": self.reserve}},
            }
        else:
            assert url.endswith("/opus/detail")
            modules = [{"module_type": "MODULE_TYPE_STAT",
                        "module_stat": {"favorite": {"status": self.favorite}}}]
        return {"code": 0, "data": {"item": {"modules": modules}}}

    def request_json(self, url, *args, **kwargs):
        response = {
            actions.RELATION_URL: self.relation,
            LOTTERY_NOTICE_URL: {"code": 0, "data": self.notice},
            actions.REPLY_MAIN_URL: self.replies,
            actions.SPACE_FEED_URL: {"code": -1},
        }[url]
        if isinstance(response, Exception):
            raise response
        return response

    def post_form(self, url, data, **kwargs):
        name, response = {
            actions.FOLLOW_URL: ("follow", {"code": self.follow_code}),
            actions.REPOST_URL: ("repost", self.repost),
            actions.COMMENT_URL: ("comment", self.comment),
            RESERVE_CLICK_URL: ("reserve", self.reserve_reply),
            actions.COSMO_SIMPLE_ACTION_URL: ("favorite", {"code": 65006}),
            actions.LIKE_URL: ("like", {"code": 0}),
        }[url]
        self.writes.append(name)
        if isinstance(response, Exception):
            raise response
        return response

    post_json = post_form

    def get_relation_tags(self):
        return [{"name": "临时", "tagid": 9}]

    def move_to_relation_tag(self, uid, tagid):
        assert (uid, tagid) == (88, 9)
        self.writes.append("move")
        return True

    def get_my_space_feed(self, offset=""):
        return {"items": [
            {"id_str": did, "modules": {
                "module_author": {"pub_ts": int(time.time()) - 31 * 86400},
                "module_dynamic": {"desc": {"type": 1, "rid": SOURCE}},
            }, "orig": {"uid": 88}}
            for did in (FORWARD, "303030303030303030")
        ], "has_more": False}

    def get_partition_uids(self, tagid, pn=1):
        return [88, 99]


@pytest.fixture
def platform(isolated_home, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda _: None)
    monkeypatch.setattr("src.user_data.get_active_uid", lambda: 42)
    save_config_json("participate_enhance.json", {"partition": {"enabled": True, "name": "临时"}})
    return Platform()


def join(platform, kind="转发抽奖", **kwargs):
    return participate_activity(
        platform, dynamic_id=SOURCE, lottery_type=kind, action_text="测试",
        account_uid=platform.login_uid, **kwargs,
    )


@pytest.mark.parametrize("kind", ["转发抽奖", "预约抽奖"])
@pytest.mark.parametrize("relation", [
    RuntimeError("读取失败"), httpx.ReadTimeout("未读到数据"), {"code": -1}, {"code": 0, "data": {}},
    {"code": False, "data": {"attribute": 0}}, {"code": 0.5, "data": {"attribute": 0}},
])
def test_unconfirmed_follow_never_writes_or_moves(platform, kind, relation):
    platform.relation = relation
    platform.follow_code = 22014
    result = join(platform, kind)
    assert not {"follow", "move", "reserve"}.intersection(platform.writes)
    assert result.status == "failed"
    follow = next(a for a in result.actions if a.action == "follow")
    assert not follow.ok and follow.extra["state_unknown"]


@pytest.mark.parametrize("kind", ["转发抽奖", "预约抽奖"])
@pytest.mark.parametrize("code, moved", [(0, True), (22014, False), (123, False)])
def test_partition_only_receives_new_follows(platform, kind, code, moved):
    platform.relation = {"code": 0, "data": {"attribute": 0}}
    platform.follow_code = code
    result = join(platform, kind)
    assert platform.writes.count("move") == int(moved)
    follow = next(a for a in result.actions if a.action == "follow")
    assert follow.ok == (code in {0, 22014})
    if follow.ok:
        assert follow.extra["newly_followed"] is moved


@pytest.mark.parametrize("field,value,name", [
    ("like", None, "like"),
    ("favorite", None, "favorite"),
    ("notice", {"lottery_id": 1}, "repost"),
    ("notice", {}, "repost"),
    ("replies", RuntimeError("读取失败"), "comment"),
    ("replies", {"code": 0, "data": {}}, "comment"),
    ("replies", {"code": 0, "data": {"replies": [], "cursor": {"is_end": False}}}, "comment"),
    ("replies", {"code": 0, "data": {"replies": [], "cursor": {"next": 1, "is_end": False}}}, "comment"),
    ("replies", {"code": 0, "data": {"replies": [None], "cursor": {"is_end": True}}}, "comment"),
    ("replies", {"code": 0, "data": {"replies": [], "cursor": {"all_count": False}}}, "comment"),
    ("replies", {"code": 0, "data": {"replies": [], "cursor": {"all_count": 23}}}, "comment"),
    ("replies", {"code": -1}, "comment"),
])
def test_unknown_status_blocks_only_the_affected_step(platform, field, value, name):
    setattr(platform, field, value)
    result = join(platform)
    assert name not in platform.writes
    assert result.status == "failed"
    assert [a.action for a in result.actions if not a.ok and a.extra["state_unknown"]] == [name]
    assert ("repost" if name == "comment" else "comment") in platform.writes


@pytest.mark.parametrize("author, expected", [(42, True), (99, False)])
def test_comment_probe_follows_cursor_before_deciding(platform, author, expected):
    pages = []

    def request(url, *, params, **kwargs):
        assert url == actions.REPLY_MAIN_URL
        pages.append(params["next"])
        if params["next"] == 0:
            return {"code": 0, "data": {"replies": [], "cursor": {"is_end": False, "next": 7}}}
        reply = {"member": {"mid": author}, "content": {"message": "测试"}}
        return {"code": 0, "data": {"replies": [reply], "cursor": {"is_end": True}}}

    platform.request_json = request
    assert actions.has_comment(platform, rid=SOURCE, comment_type=17, action_text="测试", referer="") is expected
    assert pages == [0, 7]


@pytest.mark.parametrize("item", [None, {}, {"type": "DYNAMIC_TYPE_FORWARD", "orig": None}])
def test_malformed_space_feed_is_not_proof_of_no_repost(platform, item):
    platform.request_json = lambda *a, **kw: {"code": 0, "data": {"items": [item], "has_more": False}}
    assert actions.has_reposted_in_space_feed(platform, dynamic_id=SOURCE) is None


def test_malformed_favorite_blocks_only_the_favorite(platform):
    original = platform.get_json

    def get(url, *args, **kwargs):
        if url.endswith("/opus/detail"):
            return {"code": 0, "data": {"item": {"modules": [None]}}}
        return original(url, *args, **kwargs)

    platform.get_json = get
    result = join(platform)
    assert result.status == "failed" and platform.writes == ["repost", "comment"]
    assert result.actions[2].extra["state_unknown"]


def test_explicit_negative_flags_still_allow_writes(platform):
    platform.favorite = "0"
    platform.like = False
    platform.notice["reposted"] = "false"
    result = join(platform)
    assert result.status == "joined"
    assert platform.writes == ["like", "favorite", "repost", "comment"]


def test_missing_reserve_button_does_not_toggle_or_follow(platform):
    platform.reserve["button"] = {}
    platform.relation = {"code": 0, "data": {"attribute": 0}}
    assert join(platform, "预约抽奖").status == "failed"
    assert platform.writes == []


def test_unreadable_partition_list_never_creates_a_new_one(platform):
    platform.relation = {"code": 0, "data": {"attribute": 0}}
    platform.get_relation_tags = lambda: None
    result = join(platform)
    assert platform.writes == ["follow", "repost", "comment"]
    follow = next(a for a in result.actions if a.action == "follow")
    assert follow.extra == {"newly_followed": True, "followed_uid": 88, "partitioned": False}


@pytest.mark.parametrize("reply", [RuntimeError("评论失败"), WriteOutcomeUnknown("写入结果未知")])
def test_comment_error_retains_confirmed_repost(platform, reply):
    platform.comment = reply
    result = join(platform)
    assert result.status == "failed"
    entry, = load_action_entries_for_uid("42")
    assert entry["actions"][3]["extra"]["created_dynamic_id"] == FORWARD
    if isinstance(reply, WriteOutcomeUnknown):
        assert entry["actions"][4]["extra"]["outcome_unknown"]
    assert SOURCE not in load_participations_for_uid("42")


@pytest.mark.parametrize("kind,stop_at,previous", [
    ("转发抽奖", "comment", "repost"),
    ("预约抽奖", "reserve", "follow"),
])
def test_cancel_retains_completed_actions_without_claiming_success(platform, kind, stop_at, previous):
    def stop(step, total, message, name):
        if name == stop_at:
            raise ValueError("任务已取消")

    with pytest.raises(ValueError, match="取消"):
        join(platform, kind, on_step=stop)
    entry, = load_action_entries_for_uid("42")
    assert entry["actions"][-1]["action"] == previous
    assert stop_at not in platform.writes
    assert SOURCE not in load_participations_for_uid("42")


def test_unknown_reservation_retains_follow_without_repeating(platform):
    platform.relation = {"code": 0, "data": {"attribute": 0}}
    platform.reserve_reply = WriteOutcomeUnknown("写入结果未知")
    result = join(platform, "预约抽奖")
    assert result.status == "failed"
    assert platform.writes == ["follow", "move", "reserve"]
    entry, = load_action_entries_for_uid("42")
    assert entry["actions"][0]["extra"]["newly_followed"]
    assert entry["actions"][1]["extra"]["outcome_unknown"]


@pytest.mark.parametrize("comment", [{"code": 0}, {"code": 10001}, RuntimeError("中断")])
def test_exact_repost_survives_comment_failure_and_log_rotation(platform, comment):
    platform.comment = comment
    join(platform)
    assert clear_follows(platform)["deleted"] == 1
    with session_scope() as db:
        db.add_all(ParticipationActionRow(uid="42", status="failed", recorded_at=int(time.time()) + i)
                   for i in range(1, 500))
    assert len(load_action_entries_for_uid("42")) == 500
    platform.repost = {"code": -1}
    join(platform)
    history = load_action_entries_for_uid("42")
    assert len(history) == 500
    assert not any(a.get("extra", {}).get("created_dynamic_id") for e in history for a in e["actions"])
    assert clear_follows(platform)["deleted"] == 1


@pytest.mark.parametrize("reply", [{"code": 0}, {"code": 0, "data": {}}, {"code": 0, "data": {"dynamic_id": -1}}])
def test_missing_new_id_never_uses_legacy_source_matching(platform, reply):
    platform.repost = reply
    join(platform)
    preview = clear_follows(platform)
    assert preview["deleted"] == 0 and preview["skipped_unowned"] == 2


@pytest.mark.parametrize("kind", ["转发抽奖", "预约抽奖"])
def test_unfollow_requires_our_own_new_follow_in_the_same_partition(platform, kind):
    platform.relation = {"code": 0, "data": {"attribute": 0}}
    join(platform, kind)
    preview = clear_follows(platform, delete_dynamic=False)
    assert preview["unfollowed"] == 1
    assert preview["skipped_unowned_follows"] == 1
    assert clear_follows(platform, white_list="88")["unfollowed"] == 0
    platform.get_relation_tags = lambda: [{"name": "临时", "tagid": 8}]
    assert clear_follows(platform)["unfollowed"] == 0
    platform.get_relation_tags = lambda: [{"name": "临时", "tagid": 9}]
    calls = []
    platform.cancel_attention = lambda uid: calls.append(uid) or True
    clear_follows(platform, delete_dynamic=False, dry_run=False)
    assert calls == [88]
    assert clear_follows(platform)["unfollowed"] == 0


def test_cleaning_as_different_account_never_uses_active_ledger(platform):
    platform.relation = {"code": 0, "data": {"attribute": 0}}
    join(platform)
    platform.login_uid = 123
    result = clear_follows(platform)
    assert result["deleted"] == result["unfollowed"] == 0


@pytest.mark.parametrize("exact_first", [True, False])
def test_upgrade_preserves_failed_job_repost_and_never_revives_legacy(platform, exact_first):
    from src.db.models import CleanupOwnershipRow, SchemaMeta
    from src.db.schema import init_db

    old = {"action": "repost", "ok": True, "detail": "转发内容"}
    exact = {**old, "extra": {"created_dynamic_id": FORWARD}}
    records = [("failed", exact), ("joined", old)]
    with session_scope() as db:
        CleanupOwnershipRow.__table__.drop(db.connection())
        db.get(SchemaMeta, 1).version = 4
        for status, action in (records if exact_first else reversed(records)):
            db.add(ParticipationActionRow(uid="42", dynamic_id=SOURCE, status=status,
                                          actions_json=json.dumps([action])))
    init_db()
    items = platform.get_my_space_feed()["items"]
    platform.get_my_space_feed = lambda offset: {"items": items, "has_more": False}
    deleted = []
    platform.delete_dynamic = lambda did: deleted.append(did) or True
    assert clear_follows(platform, dry_run=False)["deleted"] == 1
    assert deleted == [FORWARD]
    items.pop(0)
    init_db()
    assert clear_follows(platform)["deleted"] == 0


def test_legacy_requires_complete_unambiguous_feed(platform, seed_cleanup_ownership):
    seed_cleanup_ownership(SOURCE)
    feed = platform.get_my_space_feed()
    platform.get_my_space_feed = lambda offset: feed
    assert clear_follows(platform)["deleted"] == 0
    feed["items"].pop()
    feed["has_more"] = True
    assert clear_follows(platform)["deleted"] == 0
    feed["has_more"] = False
    assert clear_follows(platform, white_list="88")["deleted"] == 0
    assert clear_follows(platform)["deleted"] == 1


def test_invalid_whitelist_never_becomes_empty(platform):
    join(platform)
    with pytest.raises(ValueError, match="白名单"):
        clear_follows(platform, dry_run=False, white_list="88;99")


def test_uncertain_cleanup_retains_ownership_and_continues_independent_actions(platform):
    platform.relation = {"code": 0, "data": {"attribute": 0}}
    join(platform)
    calls = []

    def timeout(did):
        calls.append(did)
        raise WriteOutcomeUnknown("写入结果未知")

    platform.delete_dynamic = timeout
    platform.cancel_attention = lambda uid: calls.append(uid) or True
    report = clear_follows(platform, dry_run=False)
    assert report["outcome_unknown"] and report["deleted"] == 0
    assert report["unfollowed"] == 1 and calls == [FORWARD, 88]
    preview = clear_follows(platform)
    assert preview["deleted"] == 1 and preview["unfollowed"] == 0


def test_incomplete_repost_scan_does_not_prove_absence(platform):
    platform.request_json = lambda *a, **kw: {"code": 0, "data": {"items": [], "has_more": True}}
    assert actions.has_reposted_in_space_feed(platform, dynamic_id=SOURCE) is None
    platform.request_json = lambda *a, **kw: {"code": 0, "data": {"items": [], "has_more": False}}
    assert actions.has_reposted_in_space_feed(platform, dynamic_id=SOURCE) is False


@pytest.mark.parametrize("data", [{}, {"final_btn_status": "?"}, {"toast": "取消预约成功"}])
def test_unconfirmed_reserve_response_never_claims_success(platform, data):
    platform.reserve_reply = {"code": 0, "data": data}
    result = join(platform, "预约抽奖")
    assert result.status == "failed"
    if "toast" not in data:
        assert result.actions[-1].extra["outcome_unknown"]


def test_cleanup_never_interprets_a_failed_read_as_an_empty_partition(platform):
    platform.get_partition_uids = lambda *a, **kw: None
    assert clear_follows(platform, delete_dynamic=False)["partial"]


def test_whitelist_protects_unknown_author(platform):
    join(platform)
    feed = platform.get_my_space_feed()
    feed["items"][0]["orig"] = {}
    platform.get_my_space_feed = lambda offset: feed
    assert clear_follows(platform, white_list="88")["deleted"] == 0
