from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from dataclasses import asdict

import pytest

from src.db import SCHEMA_VERSION, db_path, get_engine, init_db, session_scope
from src.db.backups import BackupError, create_backup, list_backups
from src.db.engine import reset_engine_for_tests
from src.db.models import ActivityRow, JobRow, ParticipationActionRow, ParticipationRow
from src.db.uids import LEGACY_PARTICIPATION_UID


def _manual():
    return create_backup(kind="manual", expected_version=SCHEMA_VERSION)


def _save_v4():
    with session_scope() as session:
        session.add(ActivityRow(dynamic_id="741", payload_json='{"info":"private-text"}'))
        session.add(JobRow(id=81, action="participate", state="running", message="hidden-log"))
        session.add(ParticipationRow(uid="204", dynamic_id="741", user_status="joined"))
        session.add(ParticipationRow(uid="205", dynamic_id="741", user_status="joined"))
        session.add(ParticipationRow(uid=LEGACY_PARTICIPATION_UID, dynamic_id="745", user_status="unknown"))
        for uid, dynamic_id, actions in [
            ("204", "741", [
                {"action": "repost", "ok": True, "extra": {"created_dynamic_id": "980"}},
                {"action": "follow", "ok": True, "extra": {"newly_followed": True,
                 "followed_uid": 276, "partitioned": True, "tagid": 10}},
            ]),
            ("205", "741", [{"action": "repost", "ok": True, "detail": "成功"}]),
            ("206", "742", [{"action": "follow", "ok": True}]),
        ]:
            session.add(ParticipationActionRow(
                uid=uid, dynamic_id=dynamic_id, status="joined", message="hidden-log",
                actions_json=json.dumps(actions),
            ))
    reset_engine_for_tests()
    with closing(sqlite3.connect(db_path())) as db:
        db.executescript("""
            DROP TABLE cleanup_ownership;
            DROP TABLE job_counter;
            UPDATE schema_meta SET version=4;
        """)
    init_db()
    info, = list_backups()
    return info


def test_rehearsal_checks_each_uid_and_uses_only_the_frozen_backup(isolated_home):
    from src.db.recovery import rehearse_backup

    source = _save_v4()
    assert source.schema_version == 4
    with closing(sqlite3.connect(db_path())) as db:
        db.executescript("""
            DELETE FROM participations;
            DELETE FROM jobs;
            UPDATE job_counter SET last_id=93;
            INSERT INTO cleanup_ownership VALUES('207', 'repost', '990', '747', NULL);
        """)
    latest = _manual()
    home = os.environ.get("BINGGO_HOME")
    engine = get_engine()
    folder = db_path().parent / "db-backups"
    before = {file: file.read_bytes() for file in folder.iterdir()}

    result = rehearse_backup(source.id)
    assert result.backup == source and result.schema_version == SCHEMA_VERSION
    assert (result.activities, result.jobs, result.last_job_id) == (1, 1, 81)
    assert [(a.uid, a.participations, a.receipts, a.reposts, a.legacy_reposts, a.follows)
            for a in result.accounts] == [
        ("204", 1, 1, 1, 0, 1),
        ("205", 1, 1, 0, 1, 0),
        ("206", 0, 1, 0, 0, 0),
        (LEGACY_PARTICIPATION_UID, 1, 0, 0, 0, 0),
    ]
    report = str(asdict(result))
    assert "hidden-log" not in report and "private-text" not in report and "980" not in report.split("'accounts':")[-1]
    current = rehearse_backup(latest.id)
    assert current.jobs == 0 and current.last_job_id == 93
    assert sum(a.participations for a in current.accounts) == 0
    assert current.accounts[-1].uid == "207" and current.accounts[-1].reposts == 1
    assert get_engine() is engine and os.environ.get("BINGGO_HOME") == home
    assert {file: file.read_bytes() for file in folder.iterdir()} == before
    with closing(sqlite3.connect(db_path())) as db:
        assert db.execute("SELECT COUNT(*) FROM participations").fetchone() == (0,)
        assert db.execute("SELECT last_id FROM job_counter").fetchone() == (93,)


def test_rehearsal_does_not_need_a_live_database(isolated_home):
    from src.db.recovery import rehearse_backup

    info = _manual()
    reset_engine_for_tests()
    db_path().rename(db_path().with_suffix(".offline"))
    result = rehearse_backup(info.id)
    assert not result.accounts and not db_path().exists()
    assert result.jobs == result.activities == result.last_job_id == 0


@pytest.mark.parametrize("damage", [
    "DELETE FROM job_counter",
    "UPDATE job_counter SET last_id=-1",
    "UPDATE job_counter SET last_id=9007199254740992",
    "INSERT INTO job_counter VALUES(2,1)",
    "ALTER TABLE participation_actions DROP COLUMN actions_json",
    "DROP TABLE cleanup_ownership",
    "INSERT INTO cleanup_ownership VALUES('205','bad','50','700',NULL)",
    "INSERT INTO participations VALUES('invalid-private-text','741','joined',1,NULL)",
])
def test_sqlite_integrity_alone_cannot_certify_business_data(isolated_home, damage):
    from src.db.recovery import rehearse_backup

    with closing(sqlite3.connect(db_path())) as db:
        db.execute(damage)
        db.commit()
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    info = _manual()
    with pytest.raises(BackupError) as caught:
        rehearse_backup(info.id)
    assert "private-text" not in str(caught.value) and str(isolated_home) not in str(caught.value)
    assert len(list((db_path().parent / "db-backups").iterdir())) == 1


def test_failed_rehearsal_rolls_back_without_leaking_error_or_replacing_live(isolated_home, monkeypatch):
    from src.db import schema
    from src.db.recovery import rehearse_backup

    info = _save_v4()
    reset_engine_for_tests()
    before = db_path().read_bytes()
    called = []

    def fail(session):
        conn = session.connection()
        path = conn.exec_driver_sql("PRAGMA database_list").first()[2]
        called.append(path)
        assert conn.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "memory"
        conn.exec_driver_sql("DELETE FROM participations")
        raise RuntimeError("private-text")

    monkeypatch.setitem(schema._MIGRATIONS, 5, fail)
    with pytest.raises(BackupError) as caught:
        rehearse_backup(info.id)
    assert "private-text" not in str(caught.value)
    assert len(called) == 1 and called[0] != str(db_path())
    assert db_path().read_bytes() == before
    assert len(list((db_path().parent / "db-backups").iterdir())) == 1


def test_offline_command_without_working_db_or_server(isolated_home):
    import subprocess
    import sys
    from pathlib import Path

    command = Path(__file__).resolve().parents[1] / "scripts" / "db_backups.py"

    def run(*args):
        return subprocess.run(
            [sys.executable, "-X", "utf8", "-B", str(command), *args],
            cwd=isolated_home, capture_output=True, encoding="utf-8", timeout=30,
        )

    info = _save_v4()
    reset_engine_for_tests()
    db_path().rename(db_path().with_suffix(".offline"))
    listed = run()
    assert listed.returncode == 0 and json.loads(listed.stdout) == [asdict(info)]
    restored = run("--rehearse", info.id)
    assert restored.returncode == 0
    report = json.loads(restored.stdout)
    assert report["last_job_id"] == 81 and len(report["accounts"]) == 4
    assert "private-text" not in restored.stdout and not restored.stderr
    bad = run("--rehearse", "../untrusted")
    assert bad.returncode == 1 and "untrusted" not in bad.stderr
    assert run("--apply").returncode == 2
    assert not db_path().exists() and list_backups() == [info]
