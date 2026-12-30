from __future__ import annotations

import hashlib
import sqlite3
from collections import Counter
from collections.abc import Callable
from contextlib import nullcontext

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, SQLModel, select

from src.db.engine import get_engine
from src.db.models import CleanupOwnershipRow, JobCounterRow, ParticipationActionRow, SchemaMeta
from src.db.validation import check_layout, checked_actions
from src.writer_lock import writer_lock

# 确保全部表注册到 metadata
from src.db import models as _models  # noqa: F401

SCHEMA_VERSION = 6

_HISTORY_TABLES = {"activities", "participations", "participation_actions", "jobs"}

_JOB_V2_COLUMNS: tuple[tuple[str, str], ...] = (
    ("label", "TEXT NOT NULL DEFAULT ''"),
    ("source", "TEXT NOT NULL DEFAULT 'ui'"),
    ("params_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("result_json", "TEXT"),
    ("error_kind", "TEXT"),
)


def migrate_v1_to_v2(session: Session) -> None:
    """为已有 jobs 表补齐 v2 列与索引；列已存在则跳过（幂等）。"""
    conn = session.connection()
    table_exists = conn.execute(
        text("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'")
    ).fetchone()
    if table_exists is None:
        # create_all 应已建表；若仍无表则交由下轮 create_all/启动失败暴露
        return
    existing = {
        str(row[1])
        for row in conn.execute(text("PRAGMA table_info(jobs)")).fetchall()
    }
    for name, decl in _JOB_V2_COLUMNS:
        if name not in existing:
            conn.execute(text(f"ALTER TABLE jobs ADD COLUMN {name} {decl}"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_jobs_state ON jobs(state)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_jobs_finished_at ON jobs(finished_at)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_jobs_created_at ON jobs(created_at)"))


def migrate_v2_to_v3(session: Session) -> None:
    """v3：account_profile_cache 由单例行改为按 uid 主键。

    缓存内容可安全重建（网络失败时的回退展示），因此直接 drop 旧表，
    新表结构由 init_db 末尾的 create_all 按当前模型重建。
    """
    conn = session.connection()
    conn.execute(text("DROP TABLE IF EXISTS account_profile_cache"))


def migrate_v3_to_v4(session: Session) -> None:
    """v4：为 jobs 持久化服务端绑定的账号 UID，旧任务保持 NULL。"""
    conn = session.connection()
    table_exists = conn.execute(
        text("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'")
    ).fetchone()
    if table_exists is None:
        return
    existing = {
        str(row[1])
        for row in conn.execute(text("PRAGMA table_info(jobs)"))
    }
    if "account_uid" not in existing:
        conn.execute(text("ALTER TABLE jobs ADD COLUMN account_uid TEXT"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_jobs_account_uid ON jobs(account_uid)"))


def migrate_v4_to_v5(session: Session) -> None:
    """仅在升级时接纳旧源 ID，历史关注缺少新增与分区证据，不反推归属。"""
    from src.db.cleanup_ownership import record_ownership

    CleanupOwnershipRow.__table__.create(session.connection(), checkfirst=True)
    if not _session_table_exists(session, "participation_actions"):
        return
    rows = session.exec(select(ParticipationActionRow)).all()
    counts = Counter((row.uid, row.dynamic_id) for row in rows)
    for row in rows:
        actions = checked_actions(row.actions_json, row.context_snapshot_json)
        allow_legacy_source_fallback = row.status == "joined" and counts[row.uid, row.dynamic_id] == 1
        record_ownership(session, row.uid, row.dynamic_id, actions, legacy=allow_legacy_source_fallback)


def migrate_v5_to_v6(session: Session) -> None:
    """先保存最大编号，启动恢复随后可能清空七天前的所有任务。"""
    JobCounterRow.__table__.create(session.connection(), checkfirst=True)
    session.execute(text(
        "INSERT INTO job_counter (id, last_id) VALUES (1, :last_id) "
        "ON CONFLICT(id) DO UPDATE SET last_id = MAX(last_id, excluded.last_id)"
    ), {"last_id": _highest_job_id(session)})


def _highest_job_id(session: Session) -> int:
    if not _session_table_exists(session, "jobs"):
        return 0
    return session.execute(text("SELECT COALESCE(MAX(id), 0) FROM jobs")).scalar_one()


_MIGRATIONS: dict[int, Callable[[Session], None]] = {
    1: migrate_v1_to_v2,
    2: migrate_v2_to_v3,
    3: migrate_v3_to_v4,
    4: migrate_v4_to_v5,
    5: migrate_v5_to_v6,
}


def _read_version(conn: Connection) -> int | None:
    tables = {row[0] for row in conn.exec_driver_sql(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*'"
    )}
    rows = conn.exec_driver_sql("SELECT id, version FROM schema_meta LIMIT 2").all() if "schema_meta" in tables else []
    if not rows and not (tables - {"schema_meta"}):
        return None
    if (len(rows) != 1 or type(rows[0][0]) is not int or rows[0][0] != 1
            or type(rows[0][1]) is not int or rows[0][1] < 1):
        raise RuntimeError("数据库版本元数据缺失或损坏，已停止启动。请保留原库，核对数据目录和备份。")
    version = rows[0][1]
    if version > SCHEMA_VERSION:
        raise RuntimeError(
            f"数据库 schema_version={version} 高于本程序支持的 {SCHEMA_VERSION}，无法安全启动。"
            "请保留原库，使用支持该版本的 Binggo 打开。"
        )
    if not _HISTORY_TABLES.issubset(tables) or (version >= 5 and "cleanup_ownership" not in tables):
        raise RuntimeError("数据库关键记录表缺失，已停止启动。请保留原库，核对数据目录和备份。")
    return version


def _session_table_exists(session: Session, name: str) -> bool:
    return session.execute(
        text("SELECT 1 FROM sqlite_master WHERE type='table' AND name=:name"), {"name": name},
    ).first() is not None


def _stored_counter(session: Session) -> int | None:
    if not _session_table_exists(session, "job_counter"):
        return None
    rows = session.execute(text("SELECT id, last_id FROM job_counter LIMIT 2")).all()
    if len(rows) == 1 and type(rows[0][0]) is int and rows[0][0] == 1:
        last = rows[0][1]
        if type(last) is int and 0 <= last < 2**53 - 1:
            return last
    raise RuntimeError("任务编号记录缺失、损坏或已耗尽，无法安全启动。请保留原库并检查备份。")


def _table_digest(conn: Connection, name: str, source_version: int) -> bytes:
    table = SQLModel.metadata.tables[name]
    fields = [column.name for column in table.columns]
    if name == "jobs":
        if source_version < 2:
            for key, _ in _JOB_V2_COLUMNS:
                fields.remove(key)
        if source_version < 4:
            fields.remove("account_uid")
    columns = ", ".join(fields)
    keys = ", ".join(table.primary_key.columns.keys())
    digest = hashlib.sha256()
    for row in conn.exec_driver_sql(f"SELECT {columns} FROM {name} ORDER BY {keys}"):
        digest.update(repr(tuple(row)).encode())
        digest.update(b"\n")
    return digest.digest()


def _apply_schema(conn: Connection, version: int | None) -> None:
    if version is None:
        SQLModel.metadata.create_all(conn)
        conn.execute(SchemaMeta.__table__.insert().values(id=1, version=SCHEMA_VERSION))
        conn.execute(JobCounterRow.__table__.insert().values(id=1, last_id=0))
        return

    source_version = version
    upgrade = source_version < SCHEMA_VERSION
    with Session(bind=conn) as session:
        highest = _highest_job_id(session)
        stored = _stored_counter(session)
        if type(highest) is not int or highest < 0 or (not upgrade and (stored is None or stored < highest)):
            raise RuntimeError("任务编号记录缺失或损坏，无法安全启动。请保留原库并检查备份。")
        if upgrade:
            expected = max(highest, stored or 0)
            tables = _HISTORY_TABLES | ({"cleanup_ownership"} if version >= 5 else set())
            original = {name: _table_digest(conn, name, source_version) for name in tables}
        while version < SCHEMA_VERSION:
            migrate = _MIGRATIONS.get(version)
            if migrate is None:
                raise RuntimeError(f"缺少 schema 迁移：{version} -> {version + 1}")
            try:
                migrate(session)
                session.flush()
            except (OverflowError, ValueError, RecursionError):
                raise RuntimeError("旧库记录格式异常，已停止升级。请保留原库并检查备份。") from None
            if version == 4:
                original["cleanup_ownership"] = _table_digest(conn, "cleanup_ownership", source_version)
            version += 1
            session.execute(text("UPDATE schema_meta SET version=:v WHERE id=1"), {"v": version})
        if upgrade and _stored_counter(session) != expected:
            raise RuntimeError("升级后任务编号与升级前不一致，已停止升级。")

    SQLModel.metadata.create_all(conn)
    check_layout(conn)
    if upgrade:
        from src.db.backups import check_integrity

        check_integrity(conn.connection.driver_connection)
        if _read_version(conn) != SCHEMA_VERSION or any(
            _table_digest(conn, name, source_version) != before for name, before in original.items()
        ):
            raise RuntimeError("升级后核对失败，版本或历史记录不一致。请保留原库和升级前快照。")


def _initialize(conn: Connection) -> None:
    version = _read_version(conn)
    upgrade = version is not None and version < SCHEMA_VERSION
    with writer_lock(owner="db:upgrade") if upgrade else nullcontext():
        if version != SCHEMA_VERSION:
            # sqlite3 的默认事务模式不会在 DDL 前自动 BEGIN。
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            if version != _read_version(conn):
                raise RuntimeError("数据库版本刚刚发生变化，请核对是否有其他实例正在升级。")
        if upgrade:
            from src.db.backups import BackupError, create_backup

            try:
                create_backup(kind="upgrade", expected_version=version)
            except BackupError as exc:
                raise RuntimeError(f"升级前快照未保存，原库尚未升级。{exc}") from None
        _apply_schema(conn, version)
        conn.commit()
        try:
            wal_enabled = conn.exec_driver_sql("PRAGMA journal_mode=WAL").scalar_one() == "wal"
        except SQLAlchemyError:
            wal_enabled = False
        if not wal_enabled:
            status = "数据库升级已提交，" if upgrade else ""
            raise RuntimeError(f"{status}无法启用 WAL 日志。请关闭占用数据库的程序后重新启动。") from None


def init_db() -> None:
    """先核验版本。新库建表和旧库的全部升级步骤各在单个 SQLite 事务中完成。"""
    with get_engine().connect() as conn:
        # SQLite 关闭最后一个可写连接时会将 WAL 写回主库，拒绝高版本库时也会触发。
        db = conn.connection.driver_connection
        db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        try:
            _initialize(conn)
        except BaseException:
            conn.invalidate()
            raise
        db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, False)
