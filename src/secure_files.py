"""原子保存凭据，写入内容前核实临时文件的权限。"""
from __future__ import annotations

import logging
import os
import sys
import threading
from pathlib import Path
from uuid import uuid4

if sys.platform == "win32":
    from src import _windows_acl

logger = logging.getLogger(__name__)
_replace_lock = threading.Lock()


def private_permissions(path: Path) -> bool:
    try:
        if path.is_symlink() or not path.is_file():
            return False
        if sys.platform == "win32":
            return _windows_acl.is_private(path)
        info = path.stat()
        return info.st_uid == os.getuid() and info.st_mode & 0o077 == 0
    except OSError:
        return False


def harden_file_permissions(path: Path) -> bool:
    """仅处理指定的普通文件，不能核实权限时返回 False。"""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            return False
        if sys.platform == "win32":
            _windows_acl.protect(path)
        else:
            path.chmod(0o600)
        return private_permissions(path)
    except OSError:
        logger.warning("无法收紧凭据文件权限 %s", path.name)
        return False


def write_text_secret(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    # 保留文本流写入时的平台换行，回滚文件时直接还原原始字节。
    write_bytes_secret(path, text.replace("\n", os.linesep).encode(encoding))


def write_bytes_secret(path: Path, content: bytes) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
    if sys.platform == "win32":
        fd = _windows_acl.create_private(tmp)
    else:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            if not private_permissions(tmp):
                raise PermissionError(f"无法确认 {target.name} 仅当前用户可读写，未保存")
            stream.write(content)
        # Windows 上并发替换同一个文件可能返回 ERROR_ACCESS_DENIED。
        with _replace_lock:
            tmp.replace(target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
