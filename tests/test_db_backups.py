from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from src import secure_files
from src.db import engine
from src.db.backups import BackupError, create_backup, list_backups, verified_copy
from src.db.schema import SCHEMA_VERSION


def _manual():
    return create_backup(kind="manual", expected_version=SCHEMA_VERSION)


@pytest.mark.parametrize("mode", ["wal", "delete"])
def test_snapshot_with_writer(isolated_home, monkeypatch, mode):
    engine.reset_engine_for_tests()
    live = engine.db_path().with_name("升级 #10% 空格.db")
    engine.db_path().rename(live)
    monkeypatch.setattr(engine, "db_path", lambda: live)
    backups = live.parent / "db-backups"
    assert list_backups() == [] and not backups.exists()
    with closing(sqlite3.connect(live)) as writer:
        assert writer.execute(f"PRAGMA journal_mode={mode}").fetchone() == (mode,)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("UPDATE job_counter SET last_id=42")
        writer.commit()
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE job_counter SET last_id=43")
        info = create_backup(kind="upgrade", expected_version=SCHEMA_VERSION)
        assert writer.in_transaction
        assert writer.execute("SELECT last_id FROM job_counter").fetchone() == (43,)
        writer.commit()

    (snapshot,) = backups.iterdir()
    assert secure_files.private_permissions(snapshot)
    assert info.kind == "upgrade" and info.schema_version == SCHEMA_VERSION
    assert info.size_bytes == snapshot.stat().st_size > 0
    assert info.id.isascii() and len(info.id) <= 140
    second = _manual()
    assert second.kind == "manual" and second.id != info.id
    assert list_backups() == [second, info]
    original = snapshot.read_bytes()
    with verified_copy(info.id) as (verified, copy):
        assert verified == info and secure_files.private_permissions(copy)
        assert not copy.samefile(snapshot) and not copy.samefile(live)
        with closing(sqlite3.connect(copy)) as db:
            db.execute("PRAGMA journal_mode=MEMORY")
            assert db.execute("SELECT last_id FROM job_counter").fetchone() == (42,)
            db.execute("UPDATE job_counter SET last_id=77")
            db.commit()
        with verified_copy(info.id) as (_, other):
            assert other.parent != copy.parent
            with closing(sqlite3.connect(other)) as db:
                assert db.execute("SELECT last_id FROM job_counter").fetchone() == (42,)
        assert not other.parent.exists() and copy.exists()
    assert not copy.parent.exists() and snapshot.read_bytes() == original
    with closing(sqlite3.connect(live)) as db:
        assert db.execute("SELECT last_id FROM job_counter").fetchone() == (43,)


def test_rehearsal_failure(isolated_home):
    info = _manual()
    with pytest.raises(RuntimeError, match="migration"):
        with verified_copy(info.id) as (_, copy):
            (copy.parent / "extra").touch()
            raise RuntimeError("migration")
    assert not copy.parent.exists() and list_backups() == [info]


def test_missing_db(isolated_home):
    engine.reset_engine_for_tests()
    live = engine.db_path()
    live.unlink()
    with pytest.raises(BackupError):
        _manual()
    assert not live.exists() and list_backups() == []


def test_old_snapshot_without_live_db(isolated_home):
    engine.reset_engine_for_tests()
    live = engine.db_path()
    old = SCHEMA_VERSION - 1
    with closing(sqlite3.connect(live)) as db:
        db.execute("UPDATE schema_meta SET version=?", (old,))
        db.commit()
    before = live.read_bytes()
    info = create_backup(kind="upgrade", expected_version=old)
    assert live.read_bytes() == before
    live.rename(live.with_suffix(".saved"))
    folder = live.parent / "db-backups"
    (folder / (info.id + ".db.tmp")).touch()
    (folder / ".work-abandoned").mkdir()
    assert list_backups() == [info]
    with verified_copy(info.id) as (verified, copy):
        assert verified.schema_version == old
        with closing(sqlite3.connect(copy)) as db:
            assert db.execute("SELECT version FROM schema_meta").fetchone() == (old,)
    assert not live.exists()


def test_busy_source(isolated_home):
    engine.reset_engine_for_tests()
    with closing(sqlite3.connect(engine.db_path())) as writer:
        writer.execute("PRAGMA journal_mode=DELETE")
        writer.execute("BEGIN EXCLUSIVE")
        with pytest.raises(BackupError):
            _manual()
        assert writer.in_transaction and not list_backups()
    assert _manual().kind == "manual"


def test_no_overwrite(isolated_home, monkeypatch):
    monkeypatch.setattr("time.time_ns", lambda: 1_800_000_000_123_456_789)
    info = _manual()
    assert info.created_at == 1_800_000_000
    directory = isolated_home / "data/db-backups"
    (existing,) = directory.iterdir()
    existing.write_bytes(b"old")
    with pytest.raises(BackupError):
        _manual()
    assert existing.read_bytes() == b"old"
    assert list(directory.iterdir()) == [existing]


@pytest.mark.parametrize("sql", [
    "DELETE FROM schema_meta",
    "UPDATE schema_meta SET version=1",
    "INSERT INTO schema_meta VALUES(2,1)",
    f"DROP TABLE schema_meta; CREATE VIEW schema_meta AS SELECT 1 id, {SCHEMA_VERSION} version",
    "CREATE TABLE ref(k REFERENCES jobs(id)); INSERT INTO ref VALUES (19)",
    "PRAGMA ignore_check_constraints=ON; CREATE TABLE n(k CHECK(k>0)); INSERT INTO n VALUES (-1)",
])
def test_invalid_source(isolated_home, sql):
    with closing(sqlite3.connect(engine.db_path())) as db:
        db.executescript(sql)
    with pytest.raises(BackupError):
        _manual()
    assert list_backups() == []
    assert not list((isolated_home / "data/db-backups").glob("*"))


def test_permission_failure(isolated_home, monkeypatch):
    sizes = []

    def deny(path):
        sizes.append(path.stat().st_size)
        return False

    monkeypatch.setattr(secure_files, "private_permissions", deny)
    with pytest.raises(BackupError):
        _manual()
    assert sizes and not any(sizes)
    assert not list((isolated_home / "data/db-backups").glob("*"))


def test_corrupt_and_unsafe(isolated_home):
    info = _manual()
    directory = isolated_home / "data/db-backups"
    (snapshot,) = directory.iterdir()
    with closing(sqlite3.connect(snapshot)) as db:
        db.execute("UPDATE job_counter SET last_id=67")
        db.commit()
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert snapshot.stat().st_size == info.size_bytes
    assert list_backups() == [info]
    for key in (info.id, "../" + info.id, str(snapshot), info.id + ":data", "\x00", "私有内容"):
        with pytest.raises(BackupError) as exc:
            with verified_copy(key):
                pytest.fail("无效快照不可交给演练")
        assert key not in str(exc.value)
    assert list(directory.iterdir()) == [snapshot]


def test_unsafe_links(isolated_home):
    info = _manual()
    directory = isolated_home / "data/db-backups"
    (snapshot,) = directory.iterdir()
    extra = isolated_home / "other.db"
    extra.hardlink_to(snapshot)
    assert list_backups() == []
    with pytest.raises(BackupError), verified_copy(info.id):
        pytest.fail("不接受硬链接")
    snapshot.unlink()
    try:
        snapshot.symlink_to(extra)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("当前 Windows 用户不能创建符号链接")
        raise
    assert list_backups() == []
    with pytest.raises(BackupError), verified_copy(info.id):
        pytest.fail("不接受符号链接")
    snapshot.unlink()
    directory.rmdir()
    directory.symlink_to(isolated_home, target_is_directory=True)
    with pytest.raises(BackupError):
        _manual()
    assert list(isolated_home.glob("*.db")) == [extra]


def test_migration_bundle_skips_archives_and_scratch_files_from_both_homes(isolated_home, tmp_path):
    from zipfile import ZipFile

    from scripts.export_migrate_bundle import build_bundle

    info = _manual()
    other = tmp_path / "备用 # 目录"
    old = other / "data" / "DB-Backups"
    old.mkdir(parents=True)
    (old / "stray.db").touch()
    archive = other / "test.zip"
    with verified_copy(info.id):
        manifest = build_bundle(source_home=isolated_home, appdata_home=other, out_zip=archive)
    assert manifest["db"]["tables"]["job_counter"] == 1
    with ZipFile(archive) as bundle:
        assert "data/binggo.db" in bundle.namelist()
        assert all("db-backups" not in key.casefold() for key in bundle.namelist())
        assert info.id.encode() not in b"".join(bundle.read(key) for key in bundle.namelist())
