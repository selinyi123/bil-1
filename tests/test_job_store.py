from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from src.db.schema import SCHEMA_VERSION, init_db
from src.db.session import session_scope
from src.db.models import JobRow, SchemaMeta
from src.job_store import (
    finish_job,
    get_job,
    get_latest_job,
    insert_running_job,
    mark_interrupted_running,
    prune_old_jobs,
    sanitize_params,
    truncate_log_summary,
    update_job_progress,
)


@pytest.mark.parametrize("key", ["single", "completed", "items"])
def test_oversized_participation_keeps_only_bounded_action_facts(isolated_home, key):
    from src.job_store import RESULT_JSON_MAX_BYTES

    large = "一" * RESULT_JSON_MAX_BYTES
    source, copy = "1100000000000000001", "1100000000000000002"
    row = {"dynamic_id": source, "lottery_type": "转发抽奖", "status": "failed",
           "action_text": large, "outcome_unknown": True, "receipt_incomplete": True, "actions": [
               {"action": "follow", "ok": True, "extra": {"skipped": True}},
               {"action": "repost", "ok": True, "detail": large, "extra": {"created_dynamic_id": copy}},
               {"action": "comment", "ok": False, "extra": {"outcome_unknown": True, "junk": large}},
           ]}
    result = row if key == "single" else {key: [row], "receipt_incomplete": True}
    job = insert_running_job(action="participate" if key == "single" else "participate_triple",
                             label="参与", source="ui", account_uid=42, params={})
    assert finish_job(job, state="error", message="完成", log_summary="", result=result)
    saved = get_job(job)["result"]
    assert saved["_truncated"] and saved["outcome_unknown"] and saved["receipt_incomplete"]
    item = saved if key == "single" else saved[key][0]
    assert item["dynamic_id"] == source and item["status"] == "failed"
    assert item["lottery_type"] == "转发抽奖" and item["receipt_incomplete"]
    assert item["actions"][0]["extra"]["skipped"] is True
    assert item["actions"][1]["extra"]["created_dynamic_id"] == copy
    assert item["actions"][2]["extra"] == {"outcome_unknown": True}
    assert "action_text" not in item and len(str(saved).encode("utf-8")) < RESULT_JSON_MAX_BYTES


def test_schema_version_is_v6(isolated_home: Path) -> None:
    _ = isolated_home
    assert SCHEMA_VERSION == 6
    with session_scope() as session:
        meta = session.get(SchemaMeta, 1)
        assert meta is not None
        assert int(meta.version) == SCHEMA_VERSION


def test_v5_upgrade_saves_highest_job_number_before_history_cleanup(isolated_home):
    with session_scope() as session:
        session.execute(text("DROP TABLE IF EXISTS job_counter"))
        session.get(SchemaMeta, 1).version = 5
        session.add(JobRow(id=81, action="login", state="success", message="旧记录", finished_at=10))
        session.add(JobRow(id=17, action="login", state="success", message="保留", finished_at=90))
    init_db()
    assert get_job(81)["message"] == "旧记录"
    assert prune_old_jobs(older_than_unix=50) == 1
    assert get_job(17)["message"] == "保留"
    init_db()
    new = insert_running_job(action="login", label="新任务", source="ui", params={})
    assert new == 82
    assert finish_job(new, state="success", message="完成", log_summary="", finished_at=99)
    assert prune_old_jobs(older_than_unix=100) == 2
    init_db()
    assert get_latest_job() is None
    assert insert_running_job(action="login", label="下次", source="ui", params={}) == 83


def test_job_number_and_receipt_commit_together(isolated_home):
    first = insert_running_job(action="login", label="首条", source="ui", params={})
    with session_scope() as session:
        session.execute(text("CREATE TRIGGER reject_job BEFORE INSERT ON jobs BEGIN SELECT RAISE(ABORT, 'busy'); END"))
    with pytest.raises(IntegrityError):
        insert_running_job(action="login", label="失败", source="ui", params={})
    with session_scope() as session:
        session.execute(text("DROP TRIGGER reject_job"))
    assert insert_running_job(action="login", label="下次", source="ui", params={}) == first + 1


def test_job_numbers_stay_exact_in_browser_and_stop_before_rounding(isolated_home):
    with session_scope() as session:
        session.execute(text("UPDATE job_counter SET last_id = :n"), {"n": 2**53 - 2})
    last = insert_running_job(action="login", label="最后一个", source="ui", params={})
    assert last == 2**53 - 1
    with pytest.raises(RuntimeError, match="任务编号"):
        insert_running_job(action="login", label="无法精确表示", source="ui", params={})
    assert get_latest_job()["id"] == last
    with session_scope() as session:
        assert session.execute(text("SELECT last_id FROM job_counter")).scalar_one() == last


def test_numbers_are_unique_under_competing_transactions(isolated_home):
    def insert(_):
        return insert_running_job(action="login", label="本地样例", source="ui", params={})

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sorted(pool.map(insert, range(24))) == list(range(1, 25))


@pytest.mark.parametrize("damage", ["DROP TABLE job_counter", "DELETE FROM job_counter", "UPDATE job_counter SET last_id=0"])
def test_lost_counter_cannot_reset_receipts(isolated_home, damage):
    first = insert_running_job(action="login", label="已有任务", source="ui", params={})
    with session_scope() as session:
        session.execute(text(damage))
    with pytest.raises(RuntimeError, match="任务编号"):
        init_db()
    assert get_job(first)["label"] == "已有任务"


def test_insert_progress_finish_roundtrip(isolated_home: Path) -> None:
    _ = isolated_home
    job_id = insert_running_job(
        action="refresh_status",
        label="刷新任务状态",
        source="ui",
        params={"x": 1},
        account_uid="123456",
    )
    assert job_id > 0
    update_job_progress(
        job_id,
        step=1,
        total=1,
        message="进行中",
        log_summary="line1",
        result={"a": 1},
    )
    assert finish_job(
        job_id,
        state="success",
        message="完成",
        log_summary="line1\nline2",
        result={"a": 1, "ok": True},
        error_kind=None,
    )
    row = get_job(job_id)
    assert row is not None
    assert row["state"] == "success"
    assert row["source"] == "ui"
    assert row["account_uid"] == "123456"
    assert row["params"]["x"] == 1
    assert row["result"]["ok"] is True
    assert get_latest_job()["id"] == job_id


def test_a1_busy_does_not_require_second_row_here(isolated_home: Path) -> None:
    """占槽语义在 JobRunner；此处验证 running 行不会被 finish 以外改终态误伤。"""
    _ = isolated_home
    job_id = insert_running_job(action="login", label="扫码登录", source="ui", params={})
    assert not finish_job(
        job_id + 999,
        state="success",
        message="x",
        log_summary="",
    )
    row = get_job(job_id)
    assert row is not None
    assert row["state"] == "running"


def test_mark_interrupted_and_prune(isolated_home: Path) -> None:
    _ = isolated_home
    running_id = insert_running_job(action="refresh_all", label="一键更新", source="auto", params={})
    old_id = insert_running_job(action="refresh_status", label="刷新", source="ui", params={})
    old_finished = int(time.time()) - 8 * 86400
    assert finish_job(
        old_id,
        state="success",
        message="旧任务",
        log_summary="old",
        finished_at=old_finished,
    )
    marked = mark_interrupted_running(message="进程退出，任务中断")
    assert marked == 1
    row = get_job(running_id)
    assert row is not None
    assert row["state"] == "interrupted"
    assert row["error_kind"] == "interrupted"
    deleted = prune_old_jobs()
    assert deleted >= 1
    assert get_job(old_id) is None
    assert get_job(running_id) is not None


def test_truncate_log_summary_keeps_tail(isolated_home: Path) -> None:
    _ = isolated_home
    body = ("汉字abc" * 5000) + "TAIL_MARKER"
    out = truncate_log_summary(body, max_bytes=2048)
    assert "TAIL_MARKER" in out
    assert out.encode("utf-8").startswith("…(truncated)\n".encode("utf-8"))
    assert len(out.encode("utf-8")) <= 2048


def test_sanitize_params_strips_secrets(isolated_home: Path) -> None:
    _ = isolated_home
    cleaned = sanitize_params(
        {
            "dynamic_id": "123",
            "cookie": "SECRET",
            "api_key": "k",
            "nested": {"token": "t", "ok": 1},
        }
    )
    assert cleaned["dynamic_id"] == "123"
    assert "cookie" not in cleaned
    assert "api_key" not in cleaned
    assert "token" not in cleaned["nested"]
    assert cleaned["nested"]["ok"] == 1


def test_migrate_v1_to_v2_idempotent(isolated_home: Path) -> None:
    _ = isolated_home
    init_db()
    init_db()
    with session_scope() as session:
        meta = session.get(SchemaMeta, 1)
        assert meta is not None
        assert int(meta.version) == SCHEMA_VERSION
        # 新列可写
        row = JobRow(
            action="login",
            label="扫码登录",
            state="success",
            source="ui",
            params_json="{}",
            message="ok",
            log_summary="",
            created_at=1,
            started_at=1,
            finished_at=1,
        )
        session.add(row)
