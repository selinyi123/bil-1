"""在本次演练独占的副本上迁移，重新打开后只报告统计数字。"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool
from sqlmodel import SQLModel

from src.db.backups import BackupError, BackupInfo, check_integrity, verified_copy
from src.db.schema import SCHEMA_VERSION, _apply_schema, _read_version
from src.db.uids import LEGACY_PARTICIPATION_UID


@dataclass(frozen=True)
class AccountTotals:
    uid: str
    participations: int
    receipts: int
    reposts: int
    legacy_reposts: int
    follows: int


@dataclass(frozen=True)
class Rehearsal:
    backup: BackupInfo
    schema_version: int
    activities: int
    jobs: int
    last_job_id: int
    accounts: tuple[AccountTotals, ...]


def _account_totals(conn: Connection) -> tuple[AccountTotals, ...]:
    rows = conn.exec_driver_sql("""
        SELECT uid, SUM(participations), SUM(receipts), SUM(reposts), SUM(legacy), SUM(follows), SUM(other)
        FROM (
            SELECT uid, COUNT(*) participations, 0 receipts, 0 reposts, 0 legacy, 0 follows, 0 other
              FROM participations GROUP BY uid
            UNION ALL
            SELECT uid, 0, COUNT(*), 0, 0, 0, 0 FROM participation_actions GROUP BY uid
            UNION ALL
            SELECT uid, 0, 0, SUM(kind='repost'), SUM(kind='legacy_repost'), SUM(kind='follow'),
                   SUM(kind NOT IN ('repost', 'legacy_repost', 'follow'))
              FROM cleanup_ownership GROUP BY uid
        ) GROUP BY uid ORDER BY uid
    """)
    accounts = []
    for uid, participations, receipts, reposts, legacy, follows, other in rows:
        if uid != LEGACY_PARTICIPATION_UID and not (
            isinstance(uid, str) and uid.isascii() and uid.isdecimal() and len(uid) <= 20
        ):
            raise BackupError("账号标识异常，无法按账号核对记录。")
        if other:
            raise BackupError("存在无法识别的清理归属记录。")
        accounts.append(AccountTotals(uid, participations, receipts, reposts, legacy, follows))
    return tuple(accounts)


def _rehearse(info: BackupInfo, path: Path) -> Rehearsal:
    engine = create_engine(
        "sqlite://", poolclass=NullPool,
        creator=lambda: sqlite3.connect(path.as_uri() + "?mode=rw", uri=True),
    )
    with engine.connect() as conn:
        if conn.exec_driver_sql("PRAGMA journal_mode=MEMORY").scalar_one() != "memory":
            raise BackupError("演练副本无法启用内存日志。")
        conn.exec_driver_sql("PRAGMA temp_store=MEMORY")
        conn.exec_driver_sql("PRAGMA trusted_schema=OFF")
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        if _read_version(conn) != info.schema_version:
            raise BackupError("快照版本与库内记录不符。")
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        _apply_schema(conn, info.schema_version)
        conn.commit()

    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA query_only=ON")
        conn.exec_driver_sql("PRAGMA trusted_schema=OFF")
        conn.exec_driver_sql("PRAGMA temp_store=MEMORY")
        check_integrity(conn.connection.driver_connection)
        if _read_version(conn) != SCHEMA_VERSION:
            raise BackupError("演练副本未升级至当前版本。")
        for table in SQLModel.metadata.sorted_tables:
            conn.execute(table.select().limit(0))
        return Rehearsal(
            backup=info,
            schema_version=SCHEMA_VERSION,
            activities=conn.exec_driver_sql("SELECT COUNT(*) FROM activities").scalar_one(),
            jobs=conn.exec_driver_sql("SELECT COUNT(*) FROM jobs").scalar_one(),
            last_job_id=conn.exec_driver_sql("SELECT last_id FROM job_counter WHERE id=1").scalar_one(),
            accounts=_account_totals(conn),
        )


def rehearse_backup(backup_id: str) -> Rehearsal:
    with verified_copy(backup_id) as (info, path):
        try:
            return _rehearse(info, path)
        except BackupError:
            raise
        except (SQLAlchemyError, sqlite3.Error, RuntimeError, ValueError, TypeError, OSError):
            raise BackupError("副本升级或记录核对未通过。请核对版本，或选择其他快照重试。") from None
