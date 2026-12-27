from __future__ import annotations

from pathlib import Path

import pytest

from src.activity_store import activity_count, load_activities, replace_all_activities
from src.db.activity_codec import activity_dict_to_row, row_to_activity_dict
from src.db.engine import db_path, reset_engine_for_tests
from src.db.schema import SCHEMA_VERSION, init_db
from src.db.session import session_scope
from src.db.models import JobRow, SchemaMeta
from src.participation_store import load_participations, set_participation
from src.state_store import get_last_container, save_state, set_last_container


def test_init_db_idempotent(isolated_home: Path) -> None:
    init_db()
    init_db()
    with session_scope() as session:
        meta = session.get(SchemaMeta, 1)
        assert meta is not None
        assert int(meta.version) == SCHEMA_VERSION
    assert db_path().exists()
    assert db_path().parent == isolated_home / "data"


def test_migrate_v2_to_v3_rekeys_account_profile_cache(isolated_home: Path) -> None:
    """v3 迁移：account_profile_cache 从单例行重建为按 uid 主键（旧缓存丢弃可安全重建）。"""
    from sqlalchemy import text as sql_text

    from src.db.models import AccountProfileCacheRow

    init_db()
    with session_scope() as session:
        meta = session.get(SchemaMeta, 1)
        assert meta is not None
        # 模拟 v2 库：单例行缓存 + 版本号 2
        session.execute(sql_text("DROP TABLE account_profile_cache"))
        session.execute(
            sql_text(
                "CREATE TABLE account_profile_cache ("
                "id INTEGER PRIMARY KEY, uname TEXT, face TEXT, mid INTEGER, "
                "following INTEGER, dynamic_count INTEGER, updated_at INTEGER, raw_json TEXT)"
            )
        )
        session.execute(
            sql_text("INSERT INTO account_profile_cache (id, uname, mid) VALUES (1, 'old_user', 42)")
        )
        meta.version = 2
        session.commit()

    init_db()  # 触发 v2→v3 迁移 + create_all 重建

    with session_scope() as session:
        meta = session.get(SchemaMeta, 1)
        assert int(meta.version) == SCHEMA_VERSION
        # 旧单例行已随表重建清除；新表按 uid 主键工作
        assert session.get(AccountProfileCacheRow, 1) is None
        session.add(AccountProfileCacheRow(uid=7, uname="u7", raw_json="{}"))
        session.add(AccountProfileCacheRow(uid=8, uname="u8", raw_json="{}"))
        session.commit()
        assert session.get(AccountProfileCacheRow, 7).uname == "u7"
        assert session.get(AccountProfileCacheRow, 8).uname == "u8"


def test_migrate_v3_to_v4_adds_account_uid_without_losing_jobs(isolated_home: Path) -> None:
    """v3→v4 只增加 nullable 列，旧任务字段与终态必须保留。"""
    from sqlalchemy import text as sql_text

    init_db()
    with session_scope() as session:
        session.execute(sql_text("DROP INDEX IF EXISTS ix_jobs_account_uid"))
        session.execute(
            sql_text(
                "CREATE TABLE jobs_legacy ("
                "id INTEGER PRIMARY KEY, action TEXT, label TEXT, state TEXT, source TEXT, "
                "params_json TEXT NOT NULL DEFAULT '{}', progress_step INTEGER, "
                "progress_total INTEGER, message TEXT, log_summary TEXT NOT NULL DEFAULT '', "
                "result_json TEXT, error_kind TEXT, created_at INTEGER, started_at INTEGER, "
                "finished_at INTEGER)"
            )
        )
        session.execute(
            sql_text(
                "INSERT INTO jobs_legacy "
                "(id, action, label, state, source, params_json, progress_step, progress_total, "
                "message, log_summary, result_json, error_kind, created_at, started_at, finished_at) "
                "SELECT id, action, label, state, source, params_json, progress_step, progress_total, "
                "message, log_summary, result_json, error_kind, created_at, started_at, finished_at "
                "FROM jobs"
            )
        )
        session.execute(sql_text("DROP TABLE jobs"))
        session.execute(sql_text("ALTER TABLE jobs_legacy RENAME TO jobs"))
        session.execute(
            sql_text(
                "INSERT INTO jobs "
                "(id, action, label, state, source, params_json, progress_step, progress_total, "
                "message, log_summary, result_json, error_kind, created_at, started_at, finished_at) "
                "VALUES (41, 'refresh_status', '刷新', 'success', 'ui', '{}', 1, 1, '完成', '', '{}', NULL, 1, 1, 2)"
            )
        )
        meta = session.get(SchemaMeta, 1)
        assert meta is not None
        meta.version = 3
        session.commit()

    init_db()
    with session_scope() as session:
        meta = session.get(SchemaMeta, 1)
        assert meta is not None
        assert int(meta.version) == SCHEMA_VERSION
        row = session.get(JobRow, 41)
        assert row is not None
        assert row.state == "success"
        assert row.message == "完成"
        assert row.account_uid is None
        columns = {
            str(item[1])
            for item in session.execute(sql_text("PRAGMA table_info(jobs)"))
        }
        assert "account_uid" in columns


def test_init_db_hard_fails_on_future_schema(isolated_home: Path) -> None:
    """核心不变量：未来版本 DB 在任何写操作之前 hard fail，绝不自动降级回写。"""
    init_db()
    with session_scope() as session:
        meta = session.get(SchemaMeta, 1)
        assert meta is not None
        meta.version = SCHEMA_VERSION + 1
        session.commit()
    with pytest.raises(RuntimeError):
        init_db()
    # 版本号必须保持原样，且 init_db 失败前未产生任何结构性写入
    with session_scope() as session:
        meta = session.get(SchemaMeta, 1)
        assert meta is not None
        assert int(meta.version) == SCHEMA_VERSION + 1


def test_init_db_meta_row_missing_with_business_table_fails_closed(isolated_home: Path) -> None:
    """#31：schema_meta 行缺失但存在业务表 → 拒绝启动（fail-closed），
    绝不把元数据损坏的旧库标记为最新版本。"""
    from sqlalchemy import text as sql_text

    init_db()
    with session_scope() as session:
        session.execute(sql_text("DELETE FROM schema_meta WHERE id=1"))
        session.commit()
    with pytest.raises(RuntimeError, match="元数据"):
        init_db()
    # 拒绝启动时版本行必须保持缺失（未被写回"最新版本"）
    with session_scope() as session:
        assert session.get(SchemaMeta, 1) is None


def test_init_db_meta_row_missing_fresh_db_initializes(isolated_home: Path) -> None:
    """#31：仅 schema_meta 空表（无业务表）→ 视为真全新库，正常补齐并建表。"""
    from sqlalchemy import text as sql_text

    from src.db.engine import db_path, get_engine, reset_engine_for_tests

    reset_engine_for_tests()
    if db_path().exists():
        db_path().unlink()
    engine = get_engine()
    with engine.begin() as conn:
        conn.execute(sql_text("CREATE TABLE schema_meta (id INTEGER PRIMARY KEY, version INTEGER)"))
    init_db()
    with session_scope() as session:
        meta = session.get(SchemaMeta, 1)
        assert meta is not None
        assert int(meta.version) == SCHEMA_VERSION
        # create_all 已补建全部业务表
        assert (
            session.execute(
                sql_text("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'")
            ).fetchone()
            is not None
        )


def test_load_watch_sync_dict_fallback_users_failed_type(isolated_home: Path) -> None:
    """#24：raw_json 缺失走列 fallback 时，users_failed 必须保持 list 类型。"""
    from sqlalchemy import text as sql_text

    from src.db.snapshots import load_watch_sync_dict, save_watch_sync_dict

    save_watch_sync_dict(
        {
            "source_id": "WATCH",
            "synced_at": 1,
            "window_start": 1,
            "window_end": 2,
            "checked_at": 1,
            "activity_links": [],
            "link_count": 0,
            "users_total": 1,
            "users_ok": 0,
            "users_failed": [{"mid": 1, "name": "a", "message": "x"}],
            "user_results": [],
        }
    )
    # 清空 raw_json，强制走列 fallback 路径
    with session_scope() as session:
        session.execute(sql_text("UPDATE watch_sync_snapshots SET raw_json='' WHERE id=1"))
        session.commit()
    payload = load_watch_sync_dict()
    assert isinstance(payload["users_failed"], list)
    assert payload["users_failed"] == []
    assert payload["users_ok"] == 0
    assert payload["users_total"] == 1


def test_engine_resolves_only_on_new_home(isolated_home, monkeypatch) -> None:
    from src.db.engine import get_engine

    first = get_engine()
    original = Path.resolve
    calls = []

    def counted(path, *args, **kwargs):
        if path.name == "binggo.db":
            calls.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", counted)
    assert get_engine() is first
    assert not calls
    other = isolated_home / "other"
    monkeypatch.setattr("src.app_paths.user_home", lambda: other)
    second = get_engine()
    assert second is not first and Path(second.url.database).is_relative_to(other)
    assert calls == [other / "data" / "binggo.db"]


def test_get_engine_thread_safe_singleton(isolated_home: Path) -> None:
    """#32：get_engine 全局 singleton 并发首次创建时返回同一实例、无竞态。"""
    import threading

    from src.db.engine import get_engine, reset_engine_for_tests

    reset_engine_for_tests()
    engines: list = []
    errors: list = []

    def worker() -> None:
        try:
            engines.append(get_engine())
        except Exception as exc:  # noqa: BLE001 - 测试收集
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(engines) == 8
    assert all(e is engines[0] for e in engines)


def test_activity_codec_preserves_business_type_int(isolated_home: Path) -> None:
    _ = isolated_home
    item = {
        "dynamic_id": "1234567890123456789",
        "business_type": 10,
        "lottery_type": "互动抽奖",
        "prizes": [{"description": "奖", "winner_count": 1}],
    }
    row = activity_dict_to_row(item, updated_at=1)
    back = row_to_activity_dict(row)
    assert back["business_type"] == 10
    assert back["prizes"][0]["description"] == "奖"


def test_bulk_read_preserves_overlay_order_and_matches_single_reads(isolated_home):
    from src.activity_store import get_activity, load_payload
    from src.db.engine import get_engine

    init_db()
    with session_scope() as session:
        for key, changed in (("2", "other"), ("1", "21"), ("3", None)):
            row = activity_dict_to_row({
                "dynamic_id": key, "business_type": 12, "skipped": True,
                "repost_count": 98, "prizes": [{"description": "礼盒"}],
            }, updated_at=int(key))
            row.business_type, row.skipped, row.repost_count = changed, False, 0
            session.add(row)
    payload = load_payload()
    rows = payload["activities"]
    assert payload["updated_at"] == 3
    assert rows == [get_activity(key) for key in ("1", "2", "3")]
    assert [row["business_type"] for row in rows] == [21, "other", 12]
    assert all(r["skipped"] is False and r["repost_count"] == 0 for r in rows)
    rows[0]["prizes"].clear()
    assert load_payload()["activities"][0]["prizes"] == [{"description": "礼盒"}]
    assert not get_engine().pool.checkedout()


def test_activity_crud_counts(isolated_home: Path) -> None:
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
        ]
    )
    assert activity_count() == 2
    assert {a["dynamic_id"] for a in load_activities()} == {"1", "2"}


def test_state_checkpoint_roundtrip(isolated_home: Path) -> None:
    save_state({"sources": {}})
    assert get_last_container("DS-2") is None
    set_last_container("DS-2", "https://example.com/cv1", container_id="cv1", title="t")
    assert get_last_container("DS-2") == "https://example.com/cv1"


def test_participation_roundtrip(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.db.uids.participation_uid", lambda: "test-uid")
    monkeypatch.setattr("src.participation_store.participation_uid", lambda: "test-uid")
    set_participation("111", "已参加")
    loaded = load_participations()
    assert loaded["111"].user_status == "已参加"


def test_activity_codec_string_false_stays_false(isolated_home: Path) -> None:
    """迁移/导入数据里的字符串假值不得被 bool() 翻成 True。"""
    _ = isolated_home
    base = {
        "dynamic_id": "1234567890123456789",
        "lottery_type": "预约抽奖",
        "prizes": [{"description": "奖", "winner_count": 1}],
    }
    for raw in ("false", "False", "0", "", "no", "off", "null"):
        item = dict(base, skipped=raw, status_classified=raw, platform_participated=raw, reserve_reserved=raw)
        back = row_to_activity_dict(activity_dict_to_row(item, updated_at=1))
        assert back["skipped"] is False, raw
        assert back["status_classified"] is False, raw
        assert back["platform_participated"] is False, raw
        assert back["reserve_reserved"] is False, raw

    for raw in ("true", "1", "yes"):
        item = dict(base, skipped=raw)
        assert row_to_activity_dict(activity_dict_to_row(item, updated_at=1))["skipped"] is True, raw

    # None 仍表示"未知"，不能被压成 False
    item = dict(base, platform_participated=None)
    assert row_to_activity_dict(activity_dict_to_row(item, updated_at=1))["platform_participated"] is None
