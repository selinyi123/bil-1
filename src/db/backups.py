"""本机数据库快照。调用方负责写者互斥和版本准入。"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import stat
import time
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from src import secure_files
from src.db import engine

_Kind = Literal["upgrade", "manual"]
_ID = re.compile(r"([0-9]{19})-(upgrade|manual)-([1-9][0-9]{0,18})-([0-9a-f]{64})")
_BUSY = (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


class BackupError(RuntimeError):
    pass


@dataclass(frozen=True)
class BackupInfo:
    id: str
    kind: _Kind
    created_at: int
    schema_version: int
    size_bytes: int


def _directory(db: Path) -> Path:
    folder = db.parent / "db-backups"
    for path in (db.parent, folder):
        if path.is_symlink() or path.is_junction():
            raise BackupError("数据与快照目录不能使用链接。")
    return folder


def _regular_file(path: Path) -> os.stat_result:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise BackupError("数据库文件不存在或使用了链接。")
    return info


def _metadata(path: Path) -> BackupInfo:
    match = _ID.fullmatch(path.stem)
    if not match or path.suffix != ".db":
        raise BackupError("快照编号无效。")
    size = _regular_file(path).st_size
    if size < 512 or size % 512 or not secure_files.private_permissions(path):
        raise BackupError("快照大小异常或访问权限不安全。")
    return BackupInfo(path.stem, match[2], int(match[1]) // 10**9, int(match[3]), size)


def list_backups() -> list[BackupInfo]:
    try:
        folder = _directory(engine.db_path())
        if not folder.exists():
            return []
        result = []
        for path in folder.iterdir():
            try:
                result.append(_metadata(path))
            except (OSError, BackupError):
                continue
        return sorted(result, key=lambda info: info.id, reverse=True)
    except OSError:
        raise BackupError("无法读取本机快照目录。") from None


def check_integrity(connection: sqlite3.Connection) -> None:
    """对可写方式打开的库执行完整性和外键检查，允许开启 query_only。"""
    try:
        cursor = connection.cursor()
        cursor.row_factory = None
        if cursor.execute("PRAGMA integrity_check(1)").fetchall() != [("ok",)]:
            raise BackupError("数据库完整性检查未通过。")
        if cursor.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise BackupError("数据库存在无效的外键引用。")
    except sqlite3.Error:
        raise BackupError("无法检查数据库完整性。") from None


def _check_version(db: sqlite3.Connection, expected: int) -> None:
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='schema_meta' AND type='table'"
    ).fetchone():
        raise BackupError("数据库缺少版本表。")
    rows = db.execute(
        "SELECT id, version, typeof(id), typeof(version) FROM schema_meta LIMIT 2"
    ).fetchall()
    if rows != [(1, expected, "integer", "integer")]:
        raise BackupError("数据库版本记录缺失、异常或与预期不符。")


def _validate(path: Path, version: int) -> None:
    # SQLite 3.53.1 的只读文件连接会漏报 CHECK 约束错误。只在临时副本上用 rw。
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA query_only=ON")
        _check_version(db, version)
        check_integrity(db)


def _backup_id(path: Path, prefix: str) -> str:
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256")
    digest.update(prefix.encode("ascii"))
    return prefix + "-" + digest.hexdigest()


def _identical_upgrade(folder: Path, copy: Path, version: int) -> BackupInfo | None:
    previous = next((info for info in list_backups() if info.kind == "upgrade"), None)
    if not previous or previous.schema_version != version or previous.size_bytes != copy.stat().st_size:
        return None
    prefix = previous.id.rsplit("-", 1)[0]
    saved = folder / (previous.id + ".db")
    if _backup_id(copy, prefix) == previous.id and _backup_id(saved, prefix) == previous.id:
        return previous
    return None


@contextmanager
def _workspace(folder: Path) -> Iterator[Path]:
    work = TemporaryDirectory(dir=folder, prefix=".work-")
    try:
        path = Path(work.name) / "binggo.db"
        if os.name == "nt":
            from src import _windows_acl

            _windows_acl.protect(path.parent)
            fd = _windows_acl.create_private(path)
        else:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        if not secure_files.private_permissions(path):
            raise BackupError("不能确认数据库副本仅当前用户可读写。")
        yield path
    finally:
        try:
            work.cleanup()
        except OSError:
            raise BackupError("临时副本未能清理，请关闭占用它的程序。") from None


def _stop_if_busy(status: int, _remaining: int, _total: int) -> None:
    # sqlite3.backup 遇到 BUSY 会反复重试，连接的 timeout 不限制重试次数。
    if status in _BUSY:
        raise BackupError("数据库正忙，请稍后再创建快照。")


def create_backup(*, kind: _Kind, expected_version: int) -> BackupInfo:
    if kind not in ("manual", "upgrade") or type(expected_version) is not int or expected_version < 1:
        raise BackupError("快照类型或数据库版本无效。")
    try:
        live = engine.db_path().absolute()
        folder = _directory(live)
        _regular_file(live)
        with closing(sqlite3.connect(live.as_uri() + "?mode=ro", uri=True, timeout=2)) as src:
            src.execute("BEGIN")
            _check_version(src, expected_version)
            folder.mkdir(mode=0o700, exist_ok=True)
            with _workspace(folder) as temp:
                with closing(sqlite3.connect(temp.as_uri() + "?mode=rw", uri=True)) as dst:
                    dst.execute("PRAGMA journal_mode=MEMORY")
                    src.backup(dst, pages=256, progress=_stop_if_busy)
                src.rollback()
                _validate(temp, expected_version)
                if kind == "upgrade" and (previous := _identical_upgrade(folder, temp, expected_version)):
                    return previous
                created = time.time_ns()
                key = _backup_id(temp, f"{created:019d}-{kind}-{expected_version}")
                info = BackupInfo(key, kind, created // 10**9, expected_version, temp.stat().st_size)
                target = folder / (key + ".db")
                if os.name == "nt":
                    temp.rename(target)
                else:
                    os.link(temp, target)
                return info
    except (sqlite3.Error, OSError, ValueError) as exc:
        if getattr(exc, "sqlite_errorcode", None) in _BUSY:
            raise BackupError("数据库正忙，请稍后再创建快照。") from None
        raise BackupError("无法创建数据库快照，请检查工作库、剩余空间和目录权限。") from None


@contextmanager
def verified_copy(backup_id: str) -> Iterator[tuple[BackupInfo, Path]]:
    if not isinstance(backup_id, str) or not _ID.fullmatch(backup_id):
        raise BackupError("快照编号无效。")
    with ExitStack() as stack:
        try:
            folder = _directory(engine.db_path())
            snapshot = folder / (backup_id + ".db")
            info = _metadata(snapshot)
            temp = stack.enter_context(_workspace(folder))
            with snapshot.open("rb") as source, temp.open("wb") as target:
                if not os.path.samestat(_regular_file(snapshot), os.fstat(source.fileno())):
                    raise BackupError("快照文件已更换。")
                shutil.copyfileobj(source, target)
            if temp.stat().st_size != info.size_bytes or _backup_id(temp, backup_id.rsplit("-", 1)[0]) != backup_id:
                raise BackupError("快照校验值不符，请选择其他快照。")
            _validate(temp, info.schema_version)
        except (sqlite3.Error, OSError, ValueError):
            raise BackupError("无法读取或校验快照，请检查文件、剩余空间和目录权限。") from None
        yield info, temp
