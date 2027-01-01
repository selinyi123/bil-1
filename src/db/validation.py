from __future__ import annotations

import re

from sqlalchemy.engine import Connection
from sqlmodel import SQLModel

from src.db.backups import BackupError
from src.db.json_cols import loads_json
from src.db.models import PARTICIPATION_STATUSES
from src.db.uids import LEGACY_PARTICIPATION_UID
from src.sources.common import is_valid_dynamic_id

_UID = re.compile(r"[1-9][0-9]{0,19}")


def check_layout(conn: Connection) -> None:
    for table in SQLModel.metadata.sorted_tables:
        rows = conn.exec_driver_sql(f"PRAGMA table_info({table.name})").all()
        columns = {row[1] for row in rows}
        key = [name for _, name in sorted((row[5], row[1]) for row in rows if row[5])]
        if not set(table.columns.keys()) <= columns or key != table.primary_key.columns.keys():
            raise BackupError("数据库表缺列或主键异常，请保留原库并核对备份。")


def _check_ownership(conn: Connection) -> None:
    for kind, target, source, tag in conn.exec_driver_sql(
        "SELECT kind, target_id, dynamic_id, tagid FROM cleanup_ownership"
    ):
        if not isinstance(source, str) or not source.strip() or not isinstance(target, str):
            raise BackupError("清理归属记录缺少来源或目标。")
        if kind == "repost" and is_valid_dynamic_id(target) and target != source and target == target.strip():
            continue
        if kind == "legacy_repost" and target == source:
            continue
        if kind == "follow" and _UID.fullmatch(target) and type(tag) is int and tag > 0:
            continue
        raise BackupError("清理归属的目标、来源或分区异常，无法核对。")


def checked_actions(actions_json: str, context_json: str) -> list[dict]:
    steps = loads_json(actions_json)
    if (not isinstance(steps, list) or not all(isinstance(step, dict) for step in steps)
            or not isinstance(loads_json(context_json), dict)):
        raise BackupError("动作回执不完整，无法核对参与记录与清理归属。")
    return steps


def check_report_data(conn: Connection) -> None:
    for uid, in conn.exec_driver_sql("""
        SELECT uid FROM participations UNION SELECT uid FROM participation_actions
        UNION SELECT uid FROM cleanup_ownership
    """):
        if uid != LEGACY_PARTICIPATION_UID and not (isinstance(uid, str) and _UID.fullmatch(uid)):
            raise BackupError("账号标识异常，无法按账号核对记录。")
    if conn.exec_driver_sql("""
        SELECT 1 FROM participations
        WHERE user_status IS NULL OR user_status NOT IN (?, ?) OR typeof(updated_at) != 'integer'
              OR typeof(dynamic_id) != 'text' OR trim(dynamic_id) = '' LIMIT 1
    """, PARTICIPATION_STATUSES).first():
        raise BackupError("参与记录的状态、时间或活动编号异常，无法完整读取。")
    for actions, context in conn.exec_driver_sql("SELECT actions_json, context_snapshot_json FROM participation_actions"):
        checked_actions(actions, context)
    _check_ownership(conn)
