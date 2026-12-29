from __future__ import annotations

import json
import time
from dataclasses import FrozenInstanceError
from threading import Event
from types import SimpleNamespace

import pytest

from src.bilibili_client import BilibiliClient, WriteOutcomeUnknown
from src.clear_follows import DEFAULT_PARTITION_NAME, clear_follows
from src.config_files import save_config_json
from src.db.engine import get_engine
from src.db.models import CleanupOwnershipRow
from src.db.session import session_scope


FORWARD = "9007199254740993001"
SOURCE = "8007199254740993001"


def repost(dynamic_id=FORWARD, source=SOURCE, author=88):
    return {
        "type": "DYNAMIC_TYPE_FORWARD",
        "id_str": dynamic_id,
        "orig": {"id_str": source, "uid": author},
        "modules": {"module_author": {"pub_ts": 1000}},
    }


class Platform:
    login_uid = 42

    def __init__(self):
        self.feed = {"items": [repost()], "has_more": False}
        self.tags = [{"tagid": 7, "name": DEFAULT_PARTITION_NAME}]
        self.members = [88]
        self.writes = []

    def get_my_space_feed(self, offset):
        return self.feed

    def get_relation_tags(self):
        return self.tags

    def get_partition_members(self, tagid, pn):
        return None if self.members is None else [{"mid": uid} for uid in self.members]

    def delete_dynamic(self, dynamic_id):
        self.writes.append(("delete", dynamic_id))
        return True

    def cancel_attention(self, uid):
        self.writes.append(("unfollow", uid))
        return True


@pytest.fixture
def platform(seed_cleanup_ownership):
    seed_cleanup_ownership(members=[88, 99])
    with session_scope() as db:
        db.add(CleanupOwnershipRow(uid="42", kind="repost", target_id=FORWARD, dynamic_id=SOURCE))
    return Platform()


def preview(platform, **options):
    plans = []
    result = clear_follows(platform, on_plan=plans.append, **options)
    assert result["dry_run"] and result["blocked_reason"] == ""
    assert not platform.writes
    plan, = plans
    return plan


def test_no_implicit_authorization_from_a_previous_preview(platform):
    assert clear_follows(platform)["unfollowed"] == 1
    platform.members = [99]
    result = clear_follows(platform, dry_run=False)
    assert platform.writes == []
    assert result["blocked_reason"] == "preview_required"


@pytest.mark.parametrize("author", [True, -12, 42])
def test_invalid_or_conflicting_author_cannot_bypass_dual_whitelist(platform, author):
    platform.feed["items"][0]["modules"]["module_dynamic"] = {
        "origin": {"modules": {"module_author": {"mid": author}}},
    }
    report = clear_follows(platform, white_list="88")
    assert [i["status"] for i in report["items"]] == ["protected", "protected"]
    assert not platform.writes


def test_malformed_post_time_is_not_an_expired_repost(platform):
    platform.feed["items"][0]["modules"]["module_author"]["pub_ts"] = True
    report = clear_follows(platform)
    assert report["deleted"] == 0 and report["items"][0]["reason"] == "unknown_time"


def test_manual_member_neither_expands_nor_invalidates_the_confirmed_actions(platform):
    plan = preview(platform)
    platform.members.append(104)
    report = clear_follows(platform, dry_run=False, plan=plan)
    assert not report["blocked_reason"]
    assert platform.writes == [("delete", FORWARD), ("unfollow", 88)]
    assert report["items"][-1] == {
        "action": "unfollow", "uid": "104", "status": "skipped", "reason": "unowned",
    }


def test_conflicting_source_ids_never_authorize_a_repost_deletion(platform):
    plan = preview(platform)
    platform.feed["items"][0]["modules"]["module_dynamic"] = {"desc": {"rid": "777"}}
    report = clear_follows(platform, dry_run=False, plan=plan)
    assert report["blocked_reason"] == "targets_changed" and not platform.writes
    assert report["removed"][0]["dynamic_id"] == FORWARD
    fresh = clear_follows(platform)
    assert fresh["deleted"] == 0 and fresh["items"][0]["reason"] == "ambiguous_source"


@pytest.mark.parametrize("wrapped", [True, False])
def test_nicknames_use_the_existing_page_but_never_decide_ownership(platform, wrapped):
    client = object.__new__(BilibiliClient)
    members = [{"mid": "88", "uname": "清风\u202e\n花园"}]
    reads = []

    def read(*args, **kwargs):
        reads.append(kwargs["params"]["pn"])
        return {"code": 0, "data": {"items": members} if wrapped else members}

    client.request_json = read
    platform.get_partition_members = client.get_partition_members
    plans = []
    report = clear_follows(platform, on_plan=plans.append)
    assert [row["name"] for row in report["items"]] == ["清风 花园"] * 2
    members[0]["uname"] = "新昵称"
    result = clear_follows(platform, dry_run=False, plan=plans[0])
    assert not result["blocked_reason"] and reads == [1, 1]
    assert platform.writes == [("delete", FORWARD), ("unfollow", 88)]


def test_unreadable_members_cannot_leave_half_an_execution(platform):
    plan = preview(platform)
    platform.members = None
    result = clear_follows(platform, dry_run=False, plan=plan)
    assert platform.writes == []
    assert result["partial"] and result["blocked_reason"] == "incomplete_scan"
    assert result["incomplete_source"] == "members"
    assert result["deleted"] == result["unfollowed"] == 0


def test_equal_counts_do_not_authorize_a_different_member_or_repost(platform):
    replacement = "9007199254740993002"
    with session_scope() as db:
        db.add(CleanupOwnershipRow(uid="42", kind="repost", target_id=replacement, dynamic_id=SOURCE))
    plan = preview(platform)
    platform.members = [99]
    platform.feed["items"] = [repost(replacement)]
    report = clear_follows(platform, plan=plan, dry_run=False)
    assert report["blocked_reason"] == "targets_changed"
    assert report["deleted"] == report["unfollowed"] == 0
    assert [i.get("dynamic_id") or i["uid"] for i in report["added"]] == [replacement, "99"]
    assert [i.get("dynamic_id") or i["uid"] for i in report["removed"]] == [FORWARD, "88"]
    assert all(i["status"] == "skipped" for i in report["items"])
    assert not platform.writes


def test_replaced_ownership_for_the_same_uid_also_invalidates_the_batch(platform):
    plan = preview(platform)
    with session_scope() as db:
        db.get(CleanupOwnershipRow, ("42", "follow", "88")).dynamic_id = "333"
    report = clear_follows(platform, dry_run=False, plan=plan)
    assert not platform.writes
    assert report["blocked_reason"] == "targets_changed"
    assert report["added"][0]["source_dynamic_id"] == "333"
    assert report["removed"][0]["uid"] == report["added"][0]["uid"] == "88"


@pytest.mark.parametrize("change, reason", [
    ("account", "account_changed"), ("name", "partition_changed"), ("tagid", "partition_changed"),
    ("white_list", "options_changed"), ("max_days", "options_changed"), ("delete_dynamic", "options_changed"),
])
def test_binds_saved_partition_real_tag_account_and_options(platform, change, reason):
    plan = preview(platform)
    options = {}
    if change == "account":
        platform.login_uid = 43
    elif change == "name":
        save_config_json("participate_enhance.json", {"partition": {"enabled": True, "name": "新分区"}}, 42)
        options["partition_name"] = DEFAULT_PARTITION_NAME
    elif change == "tagid":
        platform.tags[0]["tagid"] = 8
    else:
        options[change] = {"max_days": 31, "white_list": "123", "delete_dynamic": False}[change]
    result = clear_follows(platform, dry_run=False, plan=plan, **options)
    assert not platform.writes
    assert result["blocked_reason"] == reason
    if change == "account":
        assert not result["items"] and not result["added"] and not result["removed"]


@pytest.mark.parametrize("change", ["expired_before", "expired_during", "identity_during", "config_during"])
def test_recheck_after_the_last_page_before_first_write(platform, monkeypatch, change):
    clock = SimpleNamespace(time=time.time, monotonic=lambda: 100)
    monkeypatch.setattr("src.clear_follows.time", clock)
    plan = preview(platform)

    def last_page(tagid, pn):
        if change == "identity_during":
            platform.login_uid = 99
        elif change == "config_during":
            save_config_json("participate_enhance.json", {"partition": {"enabled": True, "name": "新分区"}}, 42)
        else:
            clock.monotonic = lambda: 400
        return [{"mid": 88}]

    if change == "expired_before":
        clock.time = lambda: plan.expires_at
    platform.get_partition_members = last_page
    result = clear_follows(platform, dry_run=False, plan=plan)
    assert not platform.writes
    expected = {"identity_during": "account_changed", "config_during": "partition_changed"}
    assert result["blocked_reason"] == expected.get(change, "expired")


@pytest.mark.parametrize("fault", [
    "feed_missing", "feed_repeat", "feed_incomplete", "member_repeat", "tag_count",
    "tags_missing", "tags_duplicated", "invalid_tagid", "bad_uid", "malformed_post",
])
def test_incomplete_reads_cannot_issue_or_execute_a_plan(platform, fault):
    plan = preview(platform)
    if fault == "feed_missing":
        platform.feed = None
    elif fault == "feed_repeat":
        platform.feed.update(has_more=True, offset="same")
    elif fault == "feed_incomplete":
        del platform.feed["has_more"]
    elif fault == "member_repeat":
        platform.members = list(range(50, 100))
    elif fault == "tag_count":
        platform.tags[0]["count"] = 3
    elif fault == "tags_missing":
        platform.tags = None
    elif fault == "tags_duplicated":
        platform.tags.append({"name": DEFAULT_PARTITION_NAME, "tagid": 8})
    elif fault == "invalid_tagid":
        platform.tags[0]["tagid"] = 0
    elif fault == "bad_uid":
        platform.members.append(False)
    elif fault == "malformed_post":
        platform.feed["items"].append({})
    plans = []
    first = clear_follows(platform, on_plan=plans.append)
    second = clear_follows(platform, plan=plan, dry_run=False)
    assert not plans and not platform.writes
    for result in (first, second):
        assert result["partial"] and result["blocked_reason"] == "incomplete_scan"
        assert result["deleted"] == result["unfollowed"] == 0


def test_plan_is_not_a_mutable_receipt_and_writes_use_confirmed_order(platform):
    platform.members = [99, 88]
    plans = []
    report = clear_follows(platform, on_plan=plans.append)
    plan, = plans
    assert report["account_uid"] == "42" and report["partition_tagid"] == "7"
    assert report["items"][0] == {
        "action": "delete", "dynamic_id": FORWARD, "source_dynamic_id": SOURCE, "uid": "88",
        "status": "planned", "reason": "exact_repost", "published_at": 1000,
    }
    assert report["expires_at"] == plan.expires_at
    assert "plan" not in json.loads(json.dumps(report))
    with pytest.raises(FrozenInstanceError):
        plan.targets[0].dynamic_id = "111"
    report["items"][0]["dynamic_id"] = "111"
    report["items"].clear()
    platform.members.reverse()
    result = clear_follows(platform, dry_run=False, plan=plan)
    assert platform.writes == [("delete", FORWARD), ("unfollow", 99), ("unfollow", 88)]
    assert [i["status"] for i in result["items"]] == ["confirmed"] * 3
    assert [i.get("dynamic_id") or i["uid"] for i in result["items"]] == [FORWARD, "88", "99"]
    assert result["deleted"] == 1 and result["unfollowed"] == 2
    assert not result["receipt_incomplete"]
    later = clear_follows(platform)
    assert later["deleted"] == later["unfollowed"] == 0


def test_original_content_is_omitted_and_whitelist_protects_both_actions(platform):
    platform.feed["items"].extend([
        {"id_str": "888", "type": "DYNAMIC_TYPE_WORD", "text": "private-content"},
        repost("999", author=99),
    ])
    platform.members = [88, 99, 100]
    plan = preview(platform, white_list="88，88")
    result = clear_follows(platform, dry_run=False, plan=plan, white_list=" 088 ")
    assert "private-content" not in json.dumps(result)
    assert [(i["action"], i["status"], i["reason"]) for i in result["items"]] == [
        ("delete", "protected", "whitelist"), ("delete", "skipped", "unowned"),
        ("unfollow", "protected", "whitelist"), ("unfollow", "confirmed", "owned_follow"),
        ("unfollow", "skipped", "unowned"),
    ]
    assert result["skipped"] == 5 and result["skipped_whitelist"] == 1
    assert platform.writes == [("unfollow", 99)]


def test_rejection_and_unknown_are_distinct_preserve_ownership_and_do_not_retry(platform):
    plan = preview(platform)

    def unknown(did):
        platform.writes.append(("delete", did))
        raise WriteOutcomeUnknown("private-platform-error")

    platform.delete_dynamic = unknown
    platform.cancel_attention = lambda uid: platform.writes.append(("unfollow", uid)) or False
    result = clear_follows(platform, dry_run=False, plan=plan)
    assert platform.writes == [("delete", FORWARD), ("unfollow", 88)]
    assert [i["status"] for i in result["items"]] == ["unknown", "failed"]
    assert "private-platform-error" not in json.dumps(result)
    assert result["failed"] == 2 and result["outcome_unknown"]
    assert result["deleted"] == result["unfollowed"] == 0
    later = clear_follows(platform)
    assert later["deleted"] == later["unfollowed"] == 1


def test_cancel_records_the_inflight_confirmation_and_stops_before_next_target(platform):
    plan = preview(platform)
    cancel = Event()

    def finish(did):
        platform.writes.append(("delete", did))
        cancel.set()
        return True

    platform.delete_dynamic = finish
    result = clear_follows(platform, dry_run=False, plan=plan, cancel_event=cancel)
    assert platform.writes == [("delete", FORWARD)]
    assert result["cancelled"]
    assert [i["status"] for i in result["items"]] == ["confirmed", "cancelled"]
    assert result["deleted"] == 1 and result["unfollowed"] == result["failed"] == 0
    later = clear_follows(platform)
    assert later["deleted"] == 0 and later["unfollowed"] == 1


def test_identity_change_during_a_write_stops_the_rest_of_the_batch(platform):
    plan = preview(platform)

    def finish(did):
        platform.writes.append(("delete", did))
        platform.login_uid = 99
        return True

    platform.delete_dynamic = finish
    result = clear_follows(platform, dry_run=False, plan=plan)
    assert platform.writes == [("delete", FORWARD)]
    assert result["blocked_reason"] == "account_changed"
    assert [i["status"] for i in result["items"]] == ["confirmed", "skipped"]
    assert result["deleted"] == 1 and result["unfollowed"] == 0


def test_confirmed_write_with_failed_ledger_commit_is_not_repeated_or_erased(platform):
    plan = preview(platform)
    with get_engine().begin() as conn:
        conn.exec_driver_sql("""
            CREATE TRIGGER reject_retire BEFORE DELETE ON cleanup_ownership
            WHEN OLD.kind = 'repost' BEGIN SELECT RAISE(ABORT, 'private-db-error'); END
        """)
    result = clear_follows(platform, dry_run=False, plan=plan)
    assert platform.writes == [("delete", FORWARD), ("unfollow", 88)]
    assert result["deleted"] == result["unfollowed"] == 1
    assert result["receipt_incomplete"] and not result["outcome_unknown"]
    assert [i["status"] for i in result["items"]] == ["confirmed", "confirmed"]
    assert [i.get("receipt_incomplete", False) for i in result["items"]] == [True, False]
    assert "private-db-error" not in json.dumps(result)
    later = clear_follows(platform)
    assert later["deleted"] == 1 and later["unfollowed"] == 0


@pytest.mark.parametrize("bad_post", [
    {"id_str": "9007199254740993002", "orig": {"id_str": SOURCE}},
    {"id_str": "9007199254740993002", "type": "DYNAMIC_TYPE_WORD", "orig": {"id_str": SOURCE}},
    {"id_str": "9007199254740993002", "modules": {"module_dynamic": {"desc": {"rid": SOURCE}}}},
])
def test_unresolved_forward_cannot_make_a_manual_copy_look_unique(seed_cleanup_ownership, bad_post):
    platform = Platform()
    seed_cleanup_ownership(SOURCE, members=[88])
    plan = preview(platform)
    platform.feed["items"].append(bad_post)
    result = clear_follows(platform, dry_run=False, plan=plan)
    assert not platform.writes and result["blocked_reason"] == "incomplete_scan"
    assert result["incomplete_source"] == "feed"
    assert clear_follows(platform)["deleted"] == 0


@pytest.mark.parametrize("change", ["foreign", "missing_id", "invalid_id", "noncanonical", "boolean_id"])
def test_invalid_dynamic_or_different_account_cannot_be_approved(seed_cleanup_ownership, change):
    platform = Platform()
    seed_cleanup_ownership(SOURCE)
    post = platform.feed["items"][0]
    if change == "foreign":
        post["modules"]["module_author"]["mid"] = "666"
    else:
        post["id_str"] = {
            "missing_id": "", "invalid_id": "bogus", "noncanonical": "0" + FORWARD, "boolean_id": True,
        }[change]
    plans = []
    result = clear_follows(platform, on_plan=plans.append)
    assert result["partial"] and result["deleted"] == 0 and not plans and not platform.writes


@pytest.mark.parametrize("metadata", [
    {"total": 2}, {"has_more": True}, {"total": -1}, {"has_more": "false"}, {"total": 0},
    {"page": {"count": 2}}, {"total": True}, {"count": 2}, {"page": {"num": 2}}, {"pn": 2},
])
def test_explicitly_incomplete_relation_page_blocks_both_writes(platform, metadata):
    plan = preview(platform)
    client = object.__new__(BilibiliClient)
    client.request_json = lambda *a, **kw: {"code": 0, "data": {"items": [{"mid": 88}], **metadata}}
    platform.get_partition_members = client.get_partition_members
    report = clear_follows(platform, dry_run=False, plan=plan)
    assert report.get("incomplete_source") == "members" and not platform.writes


@pytest.mark.parametrize("new_time", [None, 456])
def test_changed_member_timestamp_is_a_replacement_even_for_same_uid(platform, new_time):
    member = {"mid": 88, "mtime": 123}
    platform.get_partition_members = lambda tagid, pn: [member]
    plan = preview(platform)
    if new_time:
        member["mtime"] = new_time
    else:
        del member["mtime"]
    report = clear_follows(platform, dry_run=False, plan=plan)
    assert report["blocked_reason"] == "targets_changed" and not platform.writes
    assert report["removed"][0]["uid"] == report["added"][0]["uid"] == "88"
    assert report["removed"][0]["relation_mtime"] == 123


@pytest.mark.parametrize("posts", [True, False])
def test_only_selected_action_is_read_and_confirmation_cannot_expand_scope(platform, posts):
    def forbidden(*args, **kwargs):
        pytest.fail("不应读取未选中的清理范围")

    if posts:
        platform.get_relation_tags = platform.get_partition_members = forbidden
    else:
        platform.get_my_space_feed = forbidden
    options = {"delete_dynamic": posts, "unfollow": not posts}
    plan = preview(platform, **options)
    wrong = clear_follows(platform, plan=plan, dry_run=False)
    assert wrong["blocked_reason"] == "options_changed" and not platform.writes
    fresh = preview(platform, **options)
    result = clear_follows(platform, plan=fresh, dry_run=False, **options)
    assert not result["blocked_reason"] and len(result["items"]) == 1
    assert platform.writes == ([("delete", FORWARD)] if posts else [("unfollow", 88)])


def test_duplicate_partition_id_and_short_repost_id_are_not_evidence(platform, seed_cleanup_ownership):
    platform.tags.append({"tagid": 7, "name": "其他分区"})
    assert clear_follows(platform)["partial"]
    fresh = Platform()
    fresh.feed["items"] = [repost("123", "700000000000000002")]
    seed_cleanup_ownership("700000000000000002")
    result = clear_follows(fresh, unfollow=False)
    assert result["items"][0]["reason"] == "invalid_target" and result["deleted"] == 0


def test_unexpected_write_failure_does_not_erase_an_earlier_confirmation(platform):
    plan = preview(platform)

    def broken(uid):
        platform.writes.append(("unfollow", uid))
        raise ValueError("private-value")

    platform.cancel_attention = broken
    report = clear_follows(platform, dry_run=False, plan=plan)
    assert platform.writes == [("delete", FORWARD), ("unfollow", 88)]
    assert [row["status"] for row in report["items"]] == ["confirmed", "unknown"]
    assert report["outcome_unknown"] and report["deleted"] == 1 and "private-value" not in str(report)


@pytest.mark.parametrize("where", ["modules", "origin_uid"])
def test_all_available_author_fields_participate_in_whitelist_protection(platform, where):
    post = platform.feed["items"][0]
    post["orig"]["uid"] = 123
    if where == "modules":
        post["orig"]["modules"] = [{"module_author": {"mid": 123}}, {"module_author": {"mid": 88}}]
    else:
        post["modules"]["module_dynamic"] = {"origin": {"uid": 88}}
    result = clear_follows(platform, white_list="88")
    assert result["deleted"] == 0 and result["items"][0]["reason"] == "unknown_author"


@pytest.mark.parametrize("field", [{"tag": [99]}, {"attribute": 0}, {"mtime": True}])
def test_inconsistent_member_record_prevents_the_whole_cleanup(platform, field):
    plan = preview(platform)
    platform.get_partition_members = lambda tagid, pn: [{"mid": 88, **field}]
    status = clear_follows(platform, plan=plan, dry_run=False)
    assert status["partial"] and not platform.writes


def test_full_last_member_page_and_21_complete_feed_pages_are_supported(platform):
    platform.tags[0].update(count=5000)
    platform.get_partition_members = lambda tagid, pn: [
        {"mid": uid, "attribute": 2, "tag": [7]} for uid in range((pn - 1) * 50 + 1, pn * 50 + 1)
    ]

    def feed(offset):
        page = int(offset or 0) + 1
        row = repost() if page == 21 else {"type": "DYNAMIC_TYPE_WORD", "id_str": str(1000 + page)}
        return {"items": [row], "offset": str(page), "has_more": page < 21}

    platform.get_my_space_feed = feed
    plan = preview(platform)
    assert len(plan.targets) == 3
    result = clear_follows(platform, dry_run=False, plan=plan)
    assert result["scanned"] == 21 and not result["partial"]
    assert platform.writes == [("delete", FORWARD), ("unfollow", 88), ("unfollow", 99)]


@pytest.mark.parametrize("action, code", [("delete", -352), ("unfollow", -509)])
def test_cleanup_limit_response_never_replays_a_cancelled_request(platform, monkeypatch, action, code):
    from unittest.mock import Mock

    client = object.__new__(BilibiliClient)
    monkeypatch.setattr(BilibiliClient, "csrf_token", property(lambda _: object()))
    cancel = Event()
    calls = []

    def respond(url, **kwargs):
        cancel.set()
        sent = kwargs["data"]
        calls.append((sent.get("dynamic_id"), sent.get("fid"), sent.get("act")))
        return Mock(json=lambda: {"code": code if len(calls) == 1 else 0})

    client._http_post = respond
    platform.delete_dynamic = client.delete_dynamic
    platform.cancel_attention = client.cancel_attention
    delete = action == "delete"
    plan = preview(platform, delete_dynamic=delete)
    report = clear_follows(platform, dry_run=False, delete_dynamic=delete, plan=plan, cancel_event=cancel)
    assert calls == ([(FORWARD, None, None)] if delete else [(None, 88, 2)])
    assert report["cancelled"] and not report["outcome_unknown"]
    assert report["failed"] == 1 and report["deleted"] == report["unfollowed"] == 0


def test_becoming_expired_after_preview_does_not_expand_the_batch(platform, monkeypatch):
    start = 1800000000
    clock = SimpleNamespace(time=lambda: start, monotonic=lambda: 10)
    monkeypatch.setattr("src.clear_follows.time", clock)
    platform.feed["items"][0]["modules"]["module_author"]["pub_ts"] = start - 30 * 86400
    plan = preview(platform)
    assert len(plan.targets) == 1 and plan.targets[0].uid == "88" and not plan.targets[0].dynamic_id
    clock.time = lambda: start + 1
    result = clear_follows(platform, dry_run=False, plan=plan)
    assert result["blocked_reason"] == "targets_changed" and not platform.writes
    assert result["added"][0]["dynamic_id"] == FORWARD


def test_disappearing_source_does_not_get_filled_from_old_evidence(platform):
    plan = preview(platform)
    del platform.feed["items"][0]["orig"]["id_str"]
    report = clear_follows(platform, plan=plan, dry_run=False)
    assert report["blocked_reason"] == "targets_changed" and not platform.writes
    assert report["removed"][0]["source_dynamic_id"] == SOURCE
    assert "source_dynamic_id" not in report["added"][0]


def test_unknown_client_exception_does_not_become_a_rejection(platform, monkeypatch):
    client = object.__new__(BilibiliClient)
    monkeypatch.setattr(BilibiliClient, "csrf_token", property(lambda _: object()))

    def lost(*args, **kwargs):
        platform.writes.append(("delete", kwargs["data"]["dynamic_id"]))
        raise RuntimeError("private-response")

    client._http_post = lost
    platform.delete_dynamic = client.delete_dynamic
    plan = preview(platform, unfollow=False)
    result = clear_follows(platform, plan=plan, dry_run=False, unfollow=False)
    assert platform.writes == [("delete", FORWARD)]
    assert result["items"][0]["status"] == "unknown" and result["outcome_unknown"]
    assert "private-response" not in str(result)
