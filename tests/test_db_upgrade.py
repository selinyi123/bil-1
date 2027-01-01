from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest
from sqlalchemy.exc import IntegrityError

from src.db.engine import db_path, reset_engine_for_tests
from src.db.schema import SCHEMA_VERSION, init_db


def _v4(*, fail_last_step=False):
    reset_engine_for_tests()
    with closing(sqlite3.connect(db_path())) as db:
        db.execute("PRAGMA journal_mode=DELETE")
        db.execute("DROP TABLE job_counter")
        db.execute("DROP TABLE cleanup_ownership")
        db.execute("UPDATE schema_meta SET version=4")
        db.execute("INSERT INTO participations(uid, dynamic_id, user_status, updated_at) VALUES ('204','741','已参加',7)")
        if fail_last_step:
            db.execute("""CREATE TRIGGER reject_v6 BEFORE UPDATE ON schema_meta WHEN NEW.version=6
                          BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
        db.commit()


@pytest.mark.parametrize("change", [
    f"UPDATE schema_meta SET version={SCHEMA_VERSION + 1}",
    "DROP TABLE schema_meta",
    "DELETE FROM schema_meta",
    "INSERT INTO schema_meta VALUES(2,1)",
    "UPDATE schema_meta SET version=5.5",
    "UPDATE schema_meta SET version=0",
])
def test_refused_version_does_not_rewrite_journal_mode_or_create_backup(isolated_home, change):
    reset_engine_for_tests()
    path = db_path()
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=DELETE")
        db.execute(change)
        db.commit()
    before = path.read_bytes()
    with pytest.raises(RuntimeError):
        init_db()
    reset_engine_for_tests()
    assert path.read_bytes() == before
    assert not (path.parent / "db-backups").exists()


def test_missing_version_with_only_unlisted_business_table_fails_closed(isolated_home):
    reset_engine_for_tests()
    path = db_path()
    path.unlink()
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE schema_meta(id INTEGER PRIMARY KEY,version INTEGER);
            CREATE TABLE watch_meta(id INTEGER PRIMARY KEY,last_synced_at INTEGER);
            INSERT INTO watch_meta VALUES(1,43);
        """)
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="元数据"):
        init_db()
    reset_engine_for_tests()
    assert path.read_bytes() == before


def test_late_failure_rolls_back_every_upgrade_including_ddl(isolated_home):
    _v4(fail_last_step=True)
    path = db_path()
    before = path.read_bytes()
    with pytest.raises(IntegrityError):
        init_db()
    reset_engine_for_tests()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT version FROM schema_meta").fetchone() == (4,)
        assert not db.execute("SELECT name FROM sqlite_master WHERE name IN ('cleanup_ownership','job_counter')").fetchall()
        assert db.execute("SELECT uid,dynamic_id FROM participations").fetchall() == [("204", "741")]
    assert path.read_bytes() == before


@pytest.mark.parametrize("damage", [
    "UPDATE participations SET dynamic_id='742' WHERE uid='204'",
    "UPDATE participations SET user_status='expired' WHERE uid='204'",
    "UPDATE participations SET uid='205' WHERE uid='204'",
    "UPDATE schema_meta SET version=4",
])
def test_upgrade_catches_same_count_changes_and_silent_version_drift(isolated_home, damage):
    _v4()
    with closing(sqlite3.connect(db_path())) as db:
        db.execute(f"""CREATE TRIGGER disturb AFTER UPDATE ON schema_meta WHEN NEW.version=6
                       BEGIN {damage}; END""")
        db.commit()
    with pytest.raises(RuntimeError, match="核对|不一致"):
        init_db()
    reset_engine_for_tests()
    with closing(sqlite3.connect(db_path())) as db:
        assert db.execute("SELECT version FROM schema_meta").fetchone() == (4,)
        assert db.execute("SELECT uid,dynamic_id,user_status FROM participations").fetchall() == [("204", "741", "已参加")]


@pytest.mark.parametrize("missing", ["activities", "jobs", "participations", "participation_actions", "cleanup_ownership"])
def test_damaged_current_database_cannot_pass_as_empty_history(isolated_home, missing):
    reset_engine_for_tests()
    with closing(sqlite3.connect(db_path())) as db:
        db.execute(f"DROP TABLE {missing}")
        db.commit()
    with pytest.raises(RuntimeError, match="缺失"):
        init_db()
    reset_engine_for_tests()
    with closing(sqlite3.connect(db_path())) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (missing,)).fetchall()


def test_v1_jobs_without_newer_columns_survive_all_migrations(isolated_home):
    _v4()
    with closing(sqlite3.connect(db_path())) as db:
        db.executescript("""
            UPDATE schema_meta SET version=1;
            DROP TABLE jobs;
            CREATE TABLE jobs(id INTEGER PRIMARY KEY, action TEXT, state TEXT, progress_step INTEGER,
                progress_total INTEGER, message TEXT, log_summary TEXT, created_at INTEGER, started_at INTEGER,
                finished_at INTEGER);
            INSERT INTO jobs VALUES(55, 'login', 'success', 1, 1, '旧任务', '摘要', 1, 1, 2);
        """)
    init_db()
    with closing(sqlite3.connect(db_path())) as db:
        assert db.execute("SELECT id,message,account_uid,source FROM jobs").fetchall() == [(55, "旧任务", None, "ui")]
        assert db.execute("SELECT last_id FROM job_counter").fetchall() == [(55,)]
        assert db.execute("SELECT version FROM schema_meta").fetchall() == [(SCHEMA_VERSION,)]
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)


def test_old_version_is_backed_up_before_ddl_and_only_once(isolated_home):
    from src.db.backups import list_backups, verified_copy

    assert list_backups() == []
    _v4()
    init_db()
    init_db()
    info, = list_backups()
    assert info.kind == "upgrade" and info.schema_version == 4
    with verified_copy(info.id) as (saved, path), closing(sqlite3.connect(path)) as db:
        assert path.resolve() != db_path().resolve()
        assert saved == info
        assert db.execute("SELECT version FROM schema_meta").fetchone() == (4,)
        assert not db.execute("SELECT name FROM sqlite_master WHERE name IN ('cleanup_ownership','job_counter')").fetchall()
        assert db.execute("SELECT uid,dynamic_id FROM participations").fetchall() == [("204", "741")]
    with closing(sqlite3.connect(db_path())) as current:
        assert current.execute("SELECT version FROM schema_meta").fetchone() == (SCHEMA_VERSION,)
    assert list_backups() == [info]


def test_storage_unavailable_blocks_upgrade_without_replacing_any_file(isolated_home):
    _v4()
    previous = db_path().read_bytes()
    blocked = db_path().parent / "db-backups"
    blocked.write_bytes(b"existing")
    with pytest.raises(RuntimeError, match="快照"):
        init_db()
    reset_engine_for_tests()
    assert db_path().read_bytes() == previous
    assert blocked.read_bytes() == b"existing"
    with closing(sqlite3.connect(db_path())) as db:
        assert db.execute("SELECT version FROM schema_meta").fetchone() == (4,)


def test_upgrade_does_not_interrupt_another_writer(isolated_home):
    from src.writer_lock import WriterLockBusy, writer_lock

    _v4()
    previous = db_path().read_bytes()
    with writer_lock(owner="other"):
        with pytest.raises(WriterLockBusy):
            init_db()
    reset_engine_for_tests()
    assert db_path().read_bytes() == previous
    assert not (db_path().parent / "db-backups").exists()
    init_db()
    with closing(sqlite3.connect(db_path())) as db:
        assert db.execute("SELECT version FROM schema_meta").fetchone() == (SCHEMA_VERSION,)


def test_upgrade_failure_keeps_an_independent_original_backup(isolated_home):
    from src.db.backups import list_backups, verified_copy

    _v4(fail_last_step=True)
    with pytest.raises(IntegrityError):
        init_db()
    reset_engine_for_tests()
    info, = list_backups()
    with closing(sqlite3.connect(db_path())) as db:
        db.execute("UPDATE participations SET user_status='changed'")
        db.commit()
    with verified_copy(info.id) as (_, path), closing(sqlite3.connect(path)) as old:
        assert old.execute("SELECT version FROM schema_meta").fetchone() == (4,)
        assert old.execute("SELECT user_status FROM participations").fetchall() == [("已参加",)]


def test_restarting_failed_upgrade_reuses_only_an_intact_identical_backup(isolated_home):
    from src.db.backups import list_backups

    _v4(fail_last_step=True)
    for _ in range(2):
        with pytest.raises(IntegrityError):
            init_db()
        reset_engine_for_tests()
    first, = list_backups()
    snapshot = db_path().parent / "db-backups" / (first.id + ".db")
    with closing(sqlite3.connect(snapshot)) as db:
        db.execute("UPDATE participations SET user_status='tampered'")
        db.commit()
    with pytest.raises(IntegrityError):
        init_db()
    reset_engine_for_tests()
    second, kept = list_backups()
    assert first == kept and first.id != second.id
    with closing(sqlite3.connect(db_path())) as db:
        db.execute("UPDATE participations SET updated_at=10")
        db.commit()
    with pytest.raises(IntegrityError):
        init_db()
    assert len(list_backups()) == 3


def test_refuse_future_wal_without_writing_back_committed_frames(isolated_home):
    reset_engine_for_tests()
    path = db_path()
    wal = path.with_name(path.name + "-wal")
    with closing(sqlite3.connect(path)) as other:
        other.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        assert other.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        other.execute("UPDATE schema_meta SET version=?", (SCHEMA_VERSION + 1,))
        other.commit()
    before = path.read_bytes(), wal.read_bytes()
    assert before[1]
    with pytest.raises(RuntimeError, match="高于"):
        init_db()
    reset_engine_for_tests()
    assert path.read_bytes() == before[0]
    assert wal.read_bytes() == before[1]


@pytest.mark.parametrize("damage", [
    "UPDATE cleanup_ownership SET uid=CASE uid WHEN '204' THEN '205' ELSE '204' END",
    "DELETE FROM cleanup_ownership",
])
def test_upgrade_guards_newly_derived_cleanup_ownership(isolated_home, damage):
    from src.db.backups import BackupError, list_backups
    from src.db.recovery import rehearse_backup

    _v4()
    with closing(sqlite3.connect(db_path())) as db:
        db.executemany("""
            INSERT INTO participation_actions(uid, recorded_at, dynamic_id, lottery_type, status, message,
                action_text, actions_json, context_snapshot_json) VALUES (?, 1, ?, '', 'joined', '', '', ?, '{}')
        """, [(str(uid), str(880000000000000000 + uid),
               '[{"action":"follow","ok":true,"extra":{"newly_followed":true,'
               '"followed_uid":' + str(uid + 397) + ',"partitioned":true,"tagid":10}}]')
              for uid in (204, 205)])
        db.executescript(f"""CREATE TRIGGER disturb AFTER UPDATE ON schema_meta WHEN NEW.version=6
                             BEGIN {damage}; END""")
    with pytest.raises(RuntimeError, match="核对|归属"):
        init_db()
    reset_engine_for_tests()
    info, = list_backups()
    with pytest.raises(BackupError):
        rehearse_backup(info.id)
    with closing(sqlite3.connect(db_path())) as db:
        assert db.execute("SELECT version FROM schema_meta").fetchone() == (4,)
        assert db.execute("SELECT COUNT(*) FROM participation_actions").fetchone() == (2,)


def test_upgrade_checks_an_existing_counter_even_when_job_history_is_empty(isolated_home):
    reset_engine_for_tests()
    with closing(sqlite3.connect(db_path())) as db:
        db.executescript("""
            UPDATE schema_meta SET version=5;
            UPDATE job_counter SET last_id=93;
            CREATE TRIGGER err AFTER UPDATE ON schema_meta WHEN NEW.version=6
            BEGIN UPDATE job_counter SET last_id=0; END;
        """)
    with pytest.raises(RuntimeError, match="编号"):
        init_db()
    reset_engine_for_tests()
    with closing(sqlite3.connect(db_path())) as db:
        assert db.execute("SELECT last_id FROM job_counter").fetchone() == (93,)
        assert db.execute("SELECT version FROM schema_meta").fetchone() == (5,)


def test_wal_mode_busy_after_commit_reports_the_committed_upgrade(isolated_home):
    from sqlalchemy import event

    from src.db import get_engine
    from src.db.backups import list_backups

    _v4()
    engine = get_engine()
    with closing(sqlite3.connect(db_path())) as reader:
        @event.listens_for(engine, "before_cursor_execute")
        def block_mode_switch(conn, cursor, statement, parameters, context, executemany):
            if statement == "PRAGMA journal_mode=WAL":
                cursor.execute("PRAGMA busy_timeout=10")
                reader.execute("BEGIN")
                assert reader.execute("SELECT version FROM schema_meta").fetchone() == (SCHEMA_VERSION,)

        with pytest.raises(RuntimeError, match="已提交.*WAL"):
            init_db()
    reset_engine_for_tests()
    init_db()
    with closing(sqlite3.connect(db_path())) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    assert len(list_backups()) == 1


def test_startup_failure_explains_the_next_step_without_raw_database_errors(isolated_home, monkeypatch):
    from src import app_paths
    from src.db.backups import list_backups

    _v4(fail_last_step=True)
    monkeypatch.setattr(app_paths, "_SEEDED", False)
    with pytest.raises(RuntimeError, match="快照") as error:
        app_paths.ensure_user_dirs()
    assert "interrupted" not in str(error.value) and "UPDATE" not in str(error.value)
    assert not app_paths._SEEDED and len(list_backups()) == 1
    with closing(sqlite3.connect(db_path())) as db:
        assert db.execute("SELECT version FROM schema_meta").fetchone() == (4,)
