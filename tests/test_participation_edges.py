"""从参与入口到台账和清理预演，仅用模拟平台。"""
from __future__ import annotations

import json
import threading
import time
from contextlib import nullcontext
from types import SimpleNamespace

import httpx
import pytest

from src import lottery_actions as actions
from src.account_context import AccountContext
from src.bilibili_client import WriteOutcomeUnknown
from src.clear_follows import clear_follows
from src.config_files import save_config_json
from src.db.engine import get_engine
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
        self.forward_time = int(time.time()) - 31 * 86400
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
                "module_author": {"pub_ts": self.forward_time},
                "module_dynamic": {"desc": {"type": 1, "rid": SOURCE}},
            }, "orig": {"uid": 88}}
            for did in (FORWARD, "303030303030303030")
        ], "has_more": False}

    def get_partition_members(self, tagid, pn=1):
        return [{"mid": 88}, {"mid": 99}]


@pytest.fixture
def platform(isolated_home, monkeypatch):
    clock = SimpleNamespace(time=time.time, sleep=lambda _: None)
    monkeypatch.setattr(actions, "time", clock)
    monkeypatch.setattr("src.participation.time", clock)
    monkeypatch.setattr("src.user_data.get_active_uid", lambda: 42)
    save_config_json("participate_enhance.json", {"partition": {"enabled": True, "name": "临时"}})
    return Platform()


def join(platform, kind="转发抽奖", **kwargs):
    return participate_activity(
        platform, dynamic_id=SOURCE, lottery_type=kind, action_text="测试",
        account_uid=platform.login_uid, **kwargs,
    )


def reject_participation_commit():
    with get_engine().begin() as conn:
        conn.exec_driver_sql("""
            CREATE TRIGGER reject_receipt BEFORE INSERT ON participations
            BEGIN SELECT RAISE(ABORT, 'private-db-error'); END
        """)


def test_local_rollback_preserves_external_receipts(platform, caplog):
    reject_participation_commit()
    result = join(platform)
    assert platform.writes == ["repost", "comment"]
    assert result.status == "joined"
    assert result.to_dict()["receipt_incomplete"] is True
    assert "本机" in result.message
    assert result.actions[3].extra["created_dynamic_id"] == FORWARD
    assert "private-db-error" not in str(result.to_dict()) + caplog.text
    assert not load_action_entries_for_uid("42")
    assert SOURCE not in load_participations_for_uid("42")
    with get_engine().connect() as conn:
        assert not conn.exec_driver_sql("SELECT 1 FROM cleanup_ownership").all()


def test_cli_reports_local_rollback_with_confirmed_platform_result(platform, monkeypatch, capsys):
    from scripts import participate
    from src.activity_store import replace_all_activities

    replace_all_activities([{"dynamic_id": SOURCE, "lottery_type": "转发抽奖", "activity_status": "未参加"}])
    reject_participation_commit()
    monkeypatch.setattr(participate, "BilibiliClient", lambda: nullcontext(platform))
    monkeypatch.setattr("sys.argv", ["participate.py", SOURCE])
    assert participate.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "joined" and result["receipt_incomplete"]
    assert result["actions"][3]["extra"]["created_dynamic_id"] == FORWARD
    assert platform.writes == ["repost", "comment"]
    assert not load_action_entries_for_uid("42")


@pytest.fixture
def participation_runner(platform, monkeypatch):
    from web.job_runner import JobRunner

    def client(*, account_context):
        assert account_context == platform.account_context
        return nullcontext(platform)

    target = {"dynamic_id": SOURCE, "lottery_type": "转发抽奖", "activity_title": "回执测试"}
    monkeypatch.setattr("web.job_runner.resolve_effective_uid", lambda: platform.login_uid)
    monkeypatch.setattr("web.job_runner.capture_current_account_context", lambda expected_uid: platform.account_context)
    monkeypatch.setattr("web.actions.BilibiliClient", client)
    monkeypatch.setattr("web.actions.ensure_activity_participatable", lambda *a, **kw: None)
    monkeypatch.setattr("web.actions.lookup_lottery_type", lambda did: target["lottery_type"])
    monkeypatch.setattr("web.actions.pick_triple_participate_targets", lambda **kw: [target])
    return JobRunner()


def run_participation(runner, action):
    job_id = runner.try_start(action, {"dynamic_id": SOURCE}, account_uid="42")
    assert job_id
    return runner.wait_until_terminal(job_id, timeout_sec=10, initial_delay_sec=0, poll_interval_sec=0.05)


@pytest.mark.parametrize("action", ["participate", "participate_triple"])
def test_confirmed_actions_survive_ledger_failure_and_restart(platform, participation_runner, action):
    from web.job_runner import JobRunner

    reject_participation_commit()
    job = run_participation(participation_runner, action)
    for status in (job, JobRunner().resolve_job_status(job.id)):
        assert status.state == "success"
        assert status.to_dict()["attention"] == "incomplete"
        assert status.result["receipt_incomplete"] is True
        assert "本机" in status.message and "private-db-error" not in str(status.to_dict())
        item = status.result if action == "participate" else status.result["items"][0]
        assert item["dynamic_id"] == SOURCE and item["status"] == "joined"
        assert item["receipt_incomplete"] and not item.get("outcome_unknown")
        assert item["actions"][3]["extra"]["created_dynamic_id"] == FORWARD
        assert "五项操作均已完成" not in status.log
        assert "○ 点赞" in status.log and "✓ 转发" in status.log
    assert platform.writes == ["repost", "comment"]
    assert SOURCE not in load_participations_for_uid("42")


def test_full_database_can_keep_verified_steps_without_replaying(platform, participation_runner):
    from sqlalchemy import event
    from web.job_runner import JobRunner

    errors = []

    def limit_pages(conn, *_):
        count = conn.execute("PRAGMA page_count").fetchone()[0]
        conn.execute(f"PRAGMA max_page_count={count}")

    def capture(error):
        errors.append(error.original_exception.sqlite_errorname)

    platform.comment = {"code": -1, "message": "评论未完成" * 1600}
    engine = get_engine()
    event.listen(engine, "checkout", limit_pages)
    event.listen(engine, "handle_error", capture)
    try:
        job = run_participation(participation_runner, "participate")
        stored = JobRunner().resolve_job_status(job.id)
        assert errors.count("SQLITE_FULL") >= 2
        assert platform.writes == ["repost", "comment"]
        assert stored.state == "error" and stored.to_dict()["attention"] == "incomplete"
        assert stored.result["dynamic_id"] == SOURCE
        assert stored.result["actions"][3]["extra"]["created_dynamic_id"] == FORWARD
        assert stored.result["actions"][4]["ok"] is False
        assert not load_action_entries_for_uid("42")
    finally:
        event.remove(engine, "checkout", limit_pages)
        event.remove(engine, "handle_error", capture)


@pytest.mark.parametrize("action", ["participate", "participate_triple"])
def test_target_is_on_disk_before_external_write(platform, participation_runner, action):
    from src.job_store import get_job

    post = platform.post_form
    rows = []

    def observe(*args, **kwargs):
        rows.append(get_job(participation_runner.get_status().id))
        return post(*args, **kwargs)

    platform.post_form = observe
    job = run_participation(participation_runner, action)
    assert job.state == "success" and len(rows) == 2
    before = rows[0]
    assert before["state"] == "running" and before["account_uid"] == "42"
    result = before["result"]
    planned = result if action == "participate" else result["targets"][0]
    assert planned["dynamic_id"] == SOURCE and "actions" not in planned and "status" not in planned


@pytest.mark.parametrize("action", ["participate", "participate_triple"])
def test_bound_job_keeps_joined_state_account_local(participation_runner, action):
    from src.activity_store import load_activities, replace_all_activities
    from web.activity_service import pick_triple_participate_targets

    replace_all_activities([{
        "dynamic_id": SOURCE, "lottery_type": "转发抽奖", "lottery_time": 4_100_000_000,
        "draw_status": "active", "activity_status": "未参加", "status_classified": True,
    }])
    job = run_participation(participation_runner, action)
    assert job.state == "success" and not job.to_dict()["attention"]
    assert SOURCE in load_participations_for_uid("42")
    assert load_activities()[0]["activity_status"] == "未参加"
    assert not pick_triple_participate_targets(viewer_uid="42")
    assert pick_triple_participate_targets(viewer_uid="43")[0]["dynamic_id"] == SOURCE


@pytest.mark.parametrize("action", ["participate", "participate_triple"])
def test_comment_timeout_and_local_rollback_remain_distinct(platform, participation_runner, action):
    from web.job_runner import JobRunner

    platform.comment = WriteOutcomeUnknown("写入结果未知")
    with get_engine().begin() as conn:
        conn.exec_driver_sql("""
            CREATE TRIGGER reject_steps BEFORE INSERT ON participation_actions
            BEGIN SELECT RAISE(ABORT, 'private-db-error'); END
        """)
    job = run_participation(participation_runner, action)
    assert platform.writes == ["repost", "comment"]
    for status in (job, JobRunner().resolve_job_status(job.id)):
        assert status.state == "error" and status.error_kind == "business_partial"
        assert status.to_dict()["attention"] == "unknown" and "本机" in status.message
        assert "TripleParticipateFailed" not in status.log
        assert "✓ 转发" in status.log and "? 评论" in status.log
        assert status.result["receipt_incomplete"] and status.result["outcome_unknown"]
        item = status.result if action == "participate" else status.result["completed"][0]
        assert item["receipt_incomplete"] and item["status"] == "failed"
        assert item["actions"][3]["extra"]["created_dynamic_id"] == FORWARD
        assert item["actions"][4]["extra"]["outcome_unknown"]
    assert not load_action_entries_for_uid("42")


@pytest.mark.parametrize("action", ["participate", "participate_triple"])
@pytest.mark.parametrize("kind", ["转发抽奖", "预约抽奖"])
def test_cancel_after_platform_confirmation_preserves_steps(platform, participation_runner, monkeypatch, action, kind):
    from web.job_runner import JobRunner

    is_reserve = kind == "预约抽奖"
    if is_reserve:
        platform.relation = {"code": 0, "data": {"attribute": 0}}
        monkeypatch.setattr("web.actions.lookup_lottery_type", lambda did: kind)
        monkeypatch.setattr("web.actions.pick_triple_participate_targets",
                            lambda **kw: [{"dynamic_id": SOURCE, "lottery_type": kind}])
    post = platform.post_form

    def cancel_on_reply(*args, **kwargs):
        reply = post(*args, **kwargs)
        assert participation_runner.cancel()
        return reply

    platform.post_form = cancel_on_reply
    job = run_participation(participation_runner, action)
    assert platform.writes == (["follow", "move"] if is_reserve else ["repost"])
    entry, = load_action_entries_for_uid("42")
    for status in (job, JobRunner().resolve_job_status(job.id)):
        assert status.state == status.error_kind == "cancelled"
        assert status.result and status.to_dict()["attention"] == "partial"
        item = status.result if action == "participate" else status.result["completed"][0]
        assert item["dynamic_id"] == SOURCE and not item.get("outcome_unknown")
        assert [step["action"] for step in item["actions"]] == [step["action"] for step in entry["actions"]]
        last = item["actions"][-1]
        assert last["ok"] is True
        assert last["extra"]["newly_followed"] if is_reserve else last["extra"]["created_dynamic_id"] == FORWARD
    assert SOURCE not in load_participations_for_uid("42")


def test_cancel_in_flight_waits_for_all_three_repost_receipts(platform, participation_runner, monkeypatch):
    from web.job_runner import JobRunner

    ids = [str(int(SOURCE) + i) for i in range(3)]
    targets = [{"dynamic_id": did, "lottery_type": "转发抽奖"} for did in ids]
    monkeypatch.setattr("web.actions.pick_triple_participate_targets", lambda **kw: targets)
    all_sent = threading.Barrier(3, action=participation_runner.cancel, timeout=5)
    post = platform.post_form

    def confirm_together(url, data, **kwargs):
        post(url, data, **kwargs)
        assert url == actions.REPOST_URL
        all_sent.wait()
        return {"code": 0, "data": {"dynamic_id_str": "2" + data["dynamic_id"][1:]}}

    platform.post_form = confirm_together
    job = run_participation(participation_runner, "participate_triple")
    assert platform.writes == ["repost"] * 3
    assert job.state == "cancelled" and not load_participations_for_uid("42")
    saved = JobRunner().resolve_job_status(job.id).result
    completed = saved["completed"]
    assert sorted(row["dynamic_id"] for row in completed) == ids
    assert [row["dynamic_id"] for row in completed] == [target["dynamic_id"] for target in saved["targets"]]
    for row in completed:
        assert row["actions"][-1]["extra"]["created_dynamic_id"] == "2" + row["dynamic_id"][1:]
        assert not row["outcome_unknown"]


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


@pytest.mark.parametrize("kind,skipped", [
    ("转发抽奖", ["like", "follow", "favorite", "repost"]),
    ("预约抽奖", ["follow", "reserve"]),
])
def test_steps_distinguish_skips_from_new_writes(platform, kind, skipped):
    platform.notice["reposted"] = True
    platform.reserve["button"]["status"] = 2
    result = join(platform, kind)
    assert result.status == "joined"
    assert platform.writes == (["comment"] if kind == "转发抽奖" else [])
    actions = result.to_dict()["actions"]
    assert [a["action"] for a in actions if a.get("extra", {}).get("skipped")] == skipped
    assert all(a["ok"] for a in actions)
    assert f"跳过 {len(skipped)} 项" in result.message


def test_compact_interact_receipt_keeps_optional_comment_distinct(platform):
    from src.job_store import compact_participation

    platform.comment = {"code": 12078, "message": "评论受限"}
    result = join(platform, "互动抽奖")
    assert result.status == "joined"
    step = compact_participation(result.to_dict())["actions"][-1]
    assert step == {"action": "comment", "ok": False, "extra": {"optional": True}}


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
    plans = []
    preview = clear_follows(platform, delete_dynamic=False, on_plan=plans.append)
    assert preview["unfollowed"] == 1
    assert preview["skipped_unowned_follows"] == 1
    assert clear_follows(platform, white_list="88")["unfollowed"] == 0
    platform.get_relation_tags = lambda: [{"name": "临时", "tagid": 8}]
    assert clear_follows(platform)["unfollowed"] == 0
    platform.get_relation_tags = lambda: [{"name": "临时", "tagid": 9}]
    calls = []
    platform.cancel_attention = lambda uid: calls.append(uid) or True
    clear_follows(platform, delete_dynamic=False, dry_run=False, plan=plans[0])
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
    plans = []
    clear_follows(platform, on_plan=plans.append)
    assert clear_follows(platform, dry_run=False, plan=plans[0])["deleted"] == 1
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
    plans = []
    clear_follows(platform, on_plan=plans.append)
    report = clear_follows(platform, dry_run=False, plan=plans[0])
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
    platform.get_partition_members = lambda *a, **kw: None
    assert clear_follows(platform, delete_dynamic=False)["partial"]


def test_whitelist_protects_unknown_author(platform):
    join(platform)
    feed = platform.get_my_space_feed()
    feed["items"][0]["orig"] = {}
    platform.get_my_space_feed = lambda offset: feed
    assert clear_follows(platform, white_list="88")["deleted"] == 0
