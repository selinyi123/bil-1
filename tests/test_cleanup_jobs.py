from dataclasses import dataclass, field
from threading import Event

import pytest
from fastapi.testclient import TestClient

from src.account_context import AccountContext
from src.clear_follows import DEFAULT_PARTITION_NAME
from web import app as app_module
from web.app import app
from web.job_runner import JobRunner


@dataclass
class Platform:
    login_uid: int = 42
    members: list[int] = field(default_factory=lambda: [81, 82])
    writes: list[tuple[str, str]] = field(default_factory=list)
    contexts: list[AccountContext | None] = field(default_factory=list)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def get_relation_tags(self):
        return [{"name": DEFAULT_PARTITION_NAME, "tagid": 7}]

    def get_partition_members(self, tagid, *, pn):
        assert tagid == 7 and pn == 1
        return [{"mid": uid} for uid in self.members]

    def get_my_space_feed(self, offset):
        return {"items": [], "has_more": False}

    def cancel_attention(self, uid):
        self.writes.append(("unfollow", str(uid)))
        return True


@pytest.fixture
def cleanup_api(monkeypatch, seed_cleanup_ownership):
    seed_cleanup_ownership(members=[81, 82, 83])
    platform = Platform()
    runner = JobRunner()
    client = TestClient(app)

    def create(*, account_context=None):
        platform.contexts.append(account_context)
        return platform

    monkeypatch.setattr("web.app.runner", runner)
    monkeypatch.setattr("web.app.get_account_profile", lambda: {"logged_in": True, "mid": platform.login_uid})
    monkeypatch.setattr("web.app.resolve_effective_uid", lambda: platform.login_uid)
    monkeypatch.setattr("web.job_runner.resolve_effective_uid", lambda: platform.login_uid)
    monkeypatch.setattr("web.job_runner.capture_current_account_context", lambda **_: AccountContext(platform.login_uid, "", ""))
    monkeypatch.setattr("web.actions.BilibiliClient", create)
    monkeypatch.setattr("web.api_errors.is_llm_ready", lambda: True)

    def submit(**params):
        response = client.post("/api/jobs", json={
            "action": "clear_follows", "expected_uid": str(platform.login_uid),
            "params": {"expected_partition": DEFAULT_PARTITION_NAME, **params},
        })
        assert response.status_code == 200, response.text
        receipt = response.json()
        assert ("preview_id" in receipt) == (params.get("dry_run") is not False)
        jid = receipt["job"]["id"]
        app_module.runner.wait_until_terminal(jid, timeout_sec=5, initial_delay_sec=0, poll_interval_sec=0.02)
        job = client.get(f"/api/jobs/{jid}").json()
        return job, receipt.get("preview_id")

    return submit, platform, client


@pytest.mark.parametrize("params", [
    {"dry_run": False},
    {"dry_run": False, "preview_id": "a" * 32},
    {"dry_run": False, "preview_id": "bad", "expected_partition": DEFAULT_PARTITION_NAME},
    {"dry_run": "false"},
    {"dry_run": 0},
    {"dryRun": False},
    {"preview_id": "a" * 32},
    {"delete_dynamic": "false"},
    {"unfollow": 1},
    {"delete_dynamic": False, "unfollow": False},
    {"targets": ["81"]},
    {"account_uid": "42"},
])
def test_invalid_cleanup_refuses_before_creating_job(cleanup_api, params):
    _, platform, client = cleanup_api
    response = client.post("/api/jobs", json={"action": "clear_follows", "params": params})
    assert not platform.writes
    assert response.status_code == 400
    assert not platform.contexts


def test_racing_confirmations_cannot_reuse_or_broadcast_an_approval(cleanup_api, monkeypatch):
    events = []
    monkeypatch.setattr("web.job_runner._publish_job_event", lambda kind, data: events.append((kind, data)))
    submit, platform, client = cleanup_api
    preview, ref = submit()
    entered, release = Event(), Event()
    read = platform.get_partition_members

    def blocked(tagid, pn):
        entered.set()
        assert release.wait(5)
        return read(tagid, pn=pn)

    platform.get_partition_members = blocked
    request = {
        "action": "clear_follows", "expected_uid": "42",
        "params": {"dry_run": False, "preview_id": ref, "expected_partition": DEFAULT_PARTITION_NAME},
    }
    try:
        first = client.post("/api/jobs", json=request)
        assert first.status_code == 200 and entered.wait(5)
        second = client.post("/api/jobs", json=request)
        assert second.status_code == 409 and not platform.writes
    finally:
        release.set()
    jid = first.json()["job"]["id"]
    app_module.runner.wait_until_terminal(jid, timeout_sec=5, initial_delay_sec=0, poll_interval_sec=0.02)
    assert client.get(f"/api/jobs/{jid}").json()["result"]["preview_job_id"] == preview["id"]
    again, _ = submit(dry_run=False, preview_id=ref)
    assert again["result"]["blocked_reason"] == "preview_invalid"
    assert platform.writes == [("unfollow", "81"), ("unfollow", "82")]
    assert ref not in str(events)
    assert any(kind == "job.terminal" for kind, _ in events)
    assert any(kind == "job.progress" and data["total"] == 2 for kind, data in events)


def test_follow_only_preview_cannot_authorize_deletions_instead(cleanup_api):
    submit, platform, _ = cleanup_api
    preview, ref = submit(delete_dynamic=False)
    assert preview["result"]["unfollow"] is True and preview["result"]["unfollowed"] == 2
    blocked, _ = submit(dry_run=False, delete_dynamic=True, unfollow=False, preview_id=ref)
    assert blocked["result"]["blocked_reason"] == "options_changed"
    assert not platform.writes


def test_same_count_different_member_blocks_entire_cleanup(cleanup_api):
    submit, platform, _ = cleanup_api
    preview, ref = submit()
    assert preview["state"] == "success" and not platform.writes
    platform.members = [81, 83]
    job, _ = submit(dry_run=False, preview_id=ref)
    assert not platform.writes
    assert job["state"] == "error"
    result = job["result"]
    assert result["blocked_reason"] == "targets_changed"
    assert [row["uid"] for row in result["added"]] == ["83"]
    assert [row["uid"] for row in result["removed"]] == ["82"]
    assert result["unfollowed"] == 0


def test_cleanup_uses_frozen_context_and_consumes_preview_once(cleanup_api, caplog):
    from src.job_store import get_job

    submit, platform, client = cleanup_api
    preview, ref = submit(white_list="82")
    assert ref and preview["label"] == "清理预演"
    assert preview["account_uid"] == "42"
    assert not platform.writes
    result = preview["result"]
    assert result["dry_run"] is True and result["unfollowed"] == 1
    assert {(row["uid"], row["status"]) for row in result["items"]} == {("81", "planned"), ("82", "protected")}
    assert ref not in str(get_job(preview["id"]))
    assert ref not in client.get("/api/jobs/current").text
    assert ref not in client.get(f"/api/jobs/{preview['id']}").text
    job, new_ref = submit(dry_run=False, preview_id=ref, white_list="82")
    assert job["state"] == "success" and job["label"] == "执行清理"
    assert job["result"]["unfollowed"] == 1 and not new_ref
    assert ref not in str(get_job(job["id"]))
    assert ref not in caplog.text
    assert len(platform.contexts) == 2
    assert all(isinstance(ctx, AccountContext) and ctx.uid == 42 for ctx in platform.contexts)
    assert platform.contexts[0] is not platform.contexts[1]
    repeated, _ = submit(dry_run=False, preview_id=ref, white_list="82")
    assert repeated["state"] == "error"
    assert repeated["result"]["blocked_reason"] == "preview_invalid"
    assert platform.writes == [("unfollow", "81")]


@pytest.mark.parametrize("change", ["new_preview", "restart", "options", "other_account", "storage"])
def test_invalidating_the_original_preview_prevents_execution_even_after_reverting(cleanup_api, change, monkeypatch):
    from unittest.mock import patch

    submit, platform, client = cleanup_api
    if change == "storage":
        with patch("web.job_runner.finish_job", return_value=False):
            preview, ref = submit()
        assert preview["attention"] == "incomplete"
    else:
        preview, ref = submit()
    assert ref and not platform.writes
    if change == "restart":
        replacement = JobRunner()
        monkeypatch.setattr(app_module, "runner", replacement)
        replacement.recover_on_startup()
        assert client.get(f"/api/jobs/{preview['id']}").json()["result"]["items"] == preview["result"]["items"]
    if change == "new_preview":
        second, newer = submit(white_list="82")
        assert second["state"] == "success" and newer != ref
    if change == "other_account":
        platform.login_uid = 45
    job, _ = submit(dry_run=False, preview_id=ref, white_list="99" if change == "options" else "")
    assert job["state"] == "error"
    assert job["result"]["blocked_reason"] == {
        "other_account": "account_changed", "options": "options_changed",
    }.get(change, "preview_invalid")
    if change == "other_account":
        assert not job["result"]["items"]
        platform.login_uid = 42
    again, _ = submit(dry_run=False, preview_id=ref)
    assert again["result"]["blocked_reason"] == "preview_invalid"
    assert not platform.writes
    if change == "new_preview":
        valid, _ = submit(dry_run=False, preview_id=newer, white_list="82")
        assert valid["state"] == "success"
        assert valid["result"]["preview_job_id"] == second["id"]
        assert platform.writes == [("unfollow", "81")]


def test_api_documents_the_reference_only_on_creation():
    from web.schemas.jobs import JobStartOut, JobStatusOut, JobSubmissionOut

    assert "preview_id" in JobSubmissionOut.model_json_schema()["properties"]
    assert "preview_id" not in JobStatusOut.model_json_schema()["properties"]
    assert "preview_id" not in JobStartOut.model_json_schema()["properties"]


def test_large_cleanup_receipt_preserves_unknowns_and_counts_in_history(isolated_home):
    from src.db.json_cols import dumps_json
    from src.job_store import RESULT_JSON_MAX_BYTES, finish_job, get_job, insert_running_job

    jid = insert_running_job(action="clear_follows", label="执行清理", source="ui", account_uid=42, params={})
    items = [
        {"action": "unfollow", "uid": str(700000 + i), "status": "confirmed", "reason": "owned_follow"}
        for i in range(1400)
    ]
    items[-1].update(status="unknown", reason="outcome_unknown")
    items[-2].update(status="failed", reason="rejected")
    items[-3].update(receipt_incomplete=True)
    result = {
        "dry_run": False, "partition_tagid": "7", "partition_name": DEFAULT_PARTITION_NAME, "account_uid": "42",
        "deleted": 0, "unfollowed": 1398, "items": items, "outcome_unknown": True, "failed": 2,
        "partial_failure": True, "receipt_incomplete": True, "preview_job_id": 123,
    }
    assert len(dumps_json(result).encode()) > RESULT_JSON_MAX_BYTES
    assert finish_job(jid, state="error", message="已结束", log_summary="", result=result)
    saved = get_job(jid)["result"]
    assert len(dumps_json(saved).encode()) <= RESULT_JSON_MAX_BYTES
    assert saved["_truncated"] and saved["item_count"] == 1400
    assert saved["outcome_unknown"] and saved["receipt_incomplete"] and saved["partial_failure"]
    assert saved["unfollowed"] == 1398 and saved["failed"] == 2 and saved["preview_job_id"] == 123
    assert all(row in saved["items"] for row in items[-3:])
    assert JobRunner().resolve_job_status(jid).to_dict()["attention"] == "unknown"


def test_under_disk_pressure_uncertain_results_precede_even_a_long_list_of_rejections():
    from src.job_store import compact_job_facts

    unknown = {"action": "unfollow", "uid": "12", "status": "unknown", "reason": "outcome_unknown"}
    failed = [{"action": "unfollow", "uid": str(1000 + i), "status": "failed"} for i in range(200)]
    result = compact_job_facts({"partition_tagid": "7", "items": [*failed, unknown]})
    assert result["items"][0] == unknown and result["item_count"] == 201


def test_first_result_and_current_target_survive_an_interrupted_batch(cleanup_api):
    from src.job_store import get_job, insert_running_job, update_job_progress

    submit, platform, _ = cleanup_api
    preview, ref = submit()
    checkpoints = []
    send = platform.cancel_attention

    def inspect(uid):
        checkpoints.append(get_job(app_module.runner.get_status().id))
        return send(uid)

    platform.cancel_attention = inspect
    terminal, _ = submit(dry_run=False, preview_id=ref)
    assert terminal["state"] == "success" and not terminal["attention"]
    assert not terminal["result"].get("_truncated")
    assert len(checkpoints) == 2
    checkpoint = checkpoints[1]["result"]
    assert checkpoint and ref not in str(checkpoint)
    assert not checkpoint["outcome_unknown"] and checkpoint["failed"] == 0
    assert checkpoint["items"][-1]["status"] == "pending"
    assert checkpoint["preview_job_id"] == preview["id"] and checkpoint["unfollowed"] == 1
    other = insert_running_job(action="clear_follows", label="执行清理", source="ui", params={}, account_uid=42)
    update_job_progress(other, step=1, total=2, message="清理中", log_summary="", result=checkpoint)
    after = JobRunner()
    after.recover_on_startup()
    detail = after.resolve_job_status(other).to_dict()
    assert detail["state"] == "interrupted" and detail["attention"] == "unknown"
    assert "取关 1 人" in detail["message"] and detail["result"]["failed"] == 1
    assert "1 项待核实" in detail["message"] and "未执行" not in detail["message"]
    assert {(row["uid"], row["status"]) for row in detail["result"]["items"]} == {
        ("81", "confirmed"), ("82", "unknown"),
    }
    assert platform.writes == [("unfollow", "81"), ("unfollow", "82")]


@pytest.mark.parametrize("status", ["confirmed", "planned"])
def test_keep_actual_targets_ahead_of_skips_in_long_receipts(status):
    import json

    from src.job_store import dumps_result_json

    actions = [{"action": "unfollow", "uid": str(1000 + i), "status": "skipped", "reason": "unowned"}
               for i in range(1100)]
    actions.append({"action": "unfollow", "uid": "77", "status": status, "reason": "owned_follow"})
    data = json.loads(dumps_result_json({"partition_tagid": "7", "items": actions}))
    assert data["_truncated"] and data["item_count"] == 1101
    assert data["items"][0] == actions[-1]


@pytest.mark.parametrize("stop_on", [1, 2])
def test_unwritable_checkpoint_blocks_the_next_request_without_hiding_completed_ones(cleanup_api, monkeypatch, stop_on):
    from src.job_store import update_job_progress

    submit, platform, _ = cleanup_api
    _, ref = submit()

    def fail_on_pending(*args, **kwargs):
        checkpoint = kwargs.get("result") or {}
        if len(checkpoint.get("items", [])) == stop_on:
            raise OSError("private-checkpoint-failure")
        return update_job_progress(*args, **kwargs)

    monkeypatch.setattr("web.job_runner.update_job_progress", fail_on_pending)
    job, _ = submit(dry_run=False, preview_id=ref)
    assert platform.writes == [("unfollow", "81")][:stop_on - 1]
    result = job["result"]
    assert job["state"] == "error" and job["attention"] == "incomplete"
    assert result["blocked_reason"] == "checkpoint_failed" and result["unfollowed"] == stop_on - 1
    assert not result["outcome_unknown"] and "private-checkpoint-failure" not in str(job)
    assert result["items"][-1]["status"] == "skipped"
    assert all(row["status"] != "pending" for row in result["items"])


def test_large_cleanup_checkpoints_preserve_uncertainty_until_terminal(
    cleanup_api, seed_cleanup_ownership, monkeypatch,
):
    from src.job_store import get_job

    submit, platform, _ = cleanup_api
    platform.members = list(range(1001, 1131))
    seed_cleanup_ownership(members=platform.members)
    events = []
    monkeypatch.setattr("web.job_runner._publish_job_event", lambda kind, data: events.append((kind, data)))

    def read(tagid, pn):
        return [{"mid": uid} for uid in platform.members[(pn - 1) * 50:pn * 50]]

    checkpoints = []

    def send(uid):
        platform.writes.append(("unfollow", str(uid)))
        if uid == platform.members[-1]:
            checkpoints.append(get_job(app_module.runner.get_status().id)["result"])
            return True
        return None if uid == platform.members[0] else False

    platform.get_partition_members = read
    platform.cancel_attention = send
    _, ref = submit(delete_dynamic=False)
    terminal, _ = submit(delete_dynamic=False, dry_run=False, preview_id=ref)
    assert platform.writes == [("unfollow", str(uid)) for uid in platform.members]
    checkpoint, = checkpoints
    assert checkpoint["item_count"] == 130 and checkpoint["failed"] == 129
    assert checkpoint["unknown_count"] == 1
    assert checkpoint["_truncated"] and len(checkpoint["items"]) == 128
    assert checkpoint["items"][-1]["uid"] == "1130" and checkpoint["items"][-1]["status"] == "pending"
    assert any(row["uid"] == "1001" and row["status"] == "unknown" for row in checkpoint["items"])
    assert terminal["state"] == "error" and terminal["attention"] == "unknown"
    assert len(terminal["result"]["items"]) == 130 and not terminal["result"].get("_truncated")
    assert terminal["result"]["unfollowed"] == 1 and terminal["result"]["failed"] == 129
    updates = [data for kind, data in events if kind == "job.progress"]
    assert len(updates) >= 130 and all("result" not in data for data in updates)


def test_interruption_totals_are_independent_of_retained_detail_count(isolated_home):
    from src.job_store import get_job, insert_running_job, mark_interrupted_running, update_job_progress

    job_id = insert_running_job(action="clear_follows", label="执行清理", source="ui", params={}, account_uid=42)
    items = [{"action": "unfollow", "uid": str(1001 + i), "status": "unknown"} for i in range(127)]
    items.append({"action": "unfollow", "uid": "5001", "status": "pending"})
    checkpoint = {
        "partition_tagid": "7", "items": items, "_truncated": True, "item_count": 330,
        "failed": 329, "unknown_count": 201, "outcome_unknown": True,
    }
    update_job_progress(job_id, step=329, total=400, message="清理中", log_summary="", result=checkpoint)
    assert mark_interrupted_running() == 1
    detail = get_job(job_id)
    assert detail["result"]["unknown_count"] == 202
    assert detail["result"]["failed"] == 330
    assert all(part in detail["message"] for part in ("128 项失败", "202 项待核实", "70 项未执行"))
