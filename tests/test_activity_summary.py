from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from src.activity_store import replace_all_activities
from web.activity_service import get_summary


def test_overview_drills_into_the_same_visible_rows_and_keeps_imported_titles(isolated_home):
    from src.db import init_db
    from web.activity_service import list_activities

    init_db()
    base = {"lottery_type": "互动抽奖", "draw_status": "active", "activity_status": "未参加"}
    rows = [
        {**base, "dynamic_id": "111111111111111111", "activity_title": "海盐饼干", "prize": "饼干礼盒"},
        {**base, "dynamic_id": "12", "prizes": [{"description": "图书", "winner_count": "待定"}]},
        {**base, "dynamic_id": "13", "prizes": [{"description": "鲜花", "winner_count": "3"}]},
        {**base, "dynamic_id": "14", "skipped": True},
        {**base, "dynamic_id": "15", "draw_status": "unknown"},
    ]
    replace_all_activities(rows)
    summary = get_summary()
    result = list_activities()
    assert summary["total_count"] == result["total"] == 3
    assert summary["counts"]["active"] == list_activities(draw="active")["total"]
    assert {row["activity_title"] for row in result["items"]} == {"海盐饼干", "图书", "鲜花 ×3"}
    assert list_activities(q="礼盒")["total"] == 1
    assert list_activities(q="海盐")["triple_targets"]["items"][0]["activity_title"] == "海盐饼干"


def test_invalid_heat_does_not_hide_other_rows_or_change_a_confirmed_zero(isolated_home):
    from src.db import init_db
    from web.activity_service import list_activities

    init_db()
    base = {"lottery_type": "互动抽奖", "draw_status": "active", "repost_fetched": True, "repost_zero_confirmed": True}
    replace_all_activities([
        {**base, "dynamic_id": str(index), "repost_count": value}
        for index, value in enumerate(("待获取", 0, 2, -1), 1)
    ])
    rows = list_activities(sort="heat")["items"]
    assert [(r["dynamic_id"], r["repost_count"], r["heat_missing"]) for r in rows] == [
        ("3", 2, False), ("1", 0, True), ("2", 0, False), ("4", 0, True),
    ]


def test_list_is_one_snapshot_and_releases_reader_on_failure(isolated_home, monkeypatch):
    from src.db import init_db
    from src.db.engine import get_engine
    from web import activity_service as service

    init_db()
    base = {"lottery_type": "互动抽奖", "draw_status": "active"}
    replace_all_activities([{**base, "dynamic_id": str(i)} for i in range(1, 6)])
    original = service.lottery_time_text
    changed = False

    def replace_once(item):
        nonlocal changed
        if not changed:
            changed = True
            replace_all_activities([{**base, "dynamic_id": "9"}])
        return original(item)

    monkeypatch.setattr(service, "lottery_time_text", replace_once)
    assert service.list_activities()["total"] == 5
    assert service.list_activities()["items"][0]["dynamic_id"] == "9"

    def fail(_):
        raise RuntimeError("display failure")

    monkeypatch.setattr(service, "lottery_time_text", fail)
    with pytest.raises(RuntimeError, match="display failure"):
        service.list_activities()
    assert not get_engine().pool.checkedout()


def test_get_summary_counts_are_consistent(isolated_home: Path, monkeypatch) -> None:
    # get_summary 还会读 ds_check_snapshots 等表，没有隔离库时单独跑会因缺表而红
    # （此前只在整套跑、由前面的用例先建好库时才通过）
    from src.db import init_db

    init_db()
    replace_all_activities(
        [
            {
                "dynamic_id": "1",
                "lottery_type": "转发抽奖",
                "draw_status": "active",
                "activity_status": "未参加",
            },
            {
                "dynamic_id": "2",
                "lottery_type": "互动抽奖",
                "draw_status": "ended",
                "activity_status": "已结束",
            },
            {
                "dynamic_id": "3",
                "lottery_type": "充电抽奖",
                "skipped": True,
                "draw_status": "active",
                "activity_status": "未参加",
            },
            {
                "dynamic_id": "4",
                "lottery_type": "转发抽奖",
                "skipped": True,
                "skip_reason": "非抽奖活动",
                "draw_status": "active",
            },
        ]
    )
    monkeypatch.setattr("web.activity_service.load_participations_for_uid", lambda uid: {})

    summary = get_summary()
    status = summary["user_status_counts"]
    draw = summary["counts"]

    assert summary["total_count"] == 2
    assert status["未参加"] + status["已参加"] + status["已结束"] == 2
    assert draw["active"] + draw["ended"] == 2
    assert draw == {"active": 1, "ended": 1}


def test_get_summary_loads_seeded_activities(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_activities = [
        {
            "dynamic_id": "1001",
            "lottery_type": "互动抽奖",
            "draw_status": "active",
            "activity_status": "未参加",
            "lottery_time": int(time.time()) + 3600,
            "prizes": [{"description": "测试奖品", "winner_count": 1}],
            "repost_count": 10,
            "repost_fetched": True,
        }
    ]
    seed_path = isolated_home / "config" / "activities_seed.json"
    seed_path.parent.mkdir(parents=True, exist_ok=True)
    seed_path.write_text(
        json.dumps({"seed_version": 1, "activities": seed_activities}, ensure_ascii=False),
        encoding="utf-8",
    )

    monkeypatch.setattr("src.activity_seed.CONFIG_DIR", isolated_home / "config")
    monkeypatch.setattr("src.activity_seed.USER_SEED_PATH", seed_path)
    monkeypatch.setattr("src.activity_seed.BUNDLED_SEED_PATH", seed_path)
    monkeypatch.setattr("web.activity_service.load_participations_for_uid", lambda uid: {})

    from src.activity_store import seed_activities_if_empty

    assert seed_activities_if_empty() is True
    summary = get_summary()
    assert summary["total_count"] == 1
    assert summary["counts"]["active"] == 1


def test_get_summary_auto_ends_expired_activity(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#30：读取路径先显式刷新过期状态，GET 摘要中过期活动仍显示为已结束。"""
    import time


    now = int(time.time())
    replace_all_activities(
        [
            {
                "dynamic_id": "1001",
                "lottery_type": "转发抽奖",
                "draw_status": "active",
                "activity_status": "未参加",
                "lottery_time": now - 10,
                "prizes": [{"description": "过期奖品", "winner_count": 1}],
                "repost_fetched": True,
            },
            {
                "dynamic_id": "1002",
                "lottery_type": "转发抽奖",
                "draw_status": "active",
                "activity_status": "未参加",
                "lottery_time": now + 3600,
                "prizes": [{"description": "进行中奖品", "winner_count": 1}],
                "repost_fetched": True,
            },
        ]
    )
    monkeypatch.setattr("web.activity_service.load_participations_for_uid", lambda uid: {})

    summary = get_summary()
    assert summary["counts"]["ended"] == 1
    assert summary["counts"]["active"] == 1
    assert summary["user_status_counts"]["已结束"] == 1
