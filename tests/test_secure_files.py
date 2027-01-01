from __future__ import annotations

import os
import stat
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from src.secure_files import harden_file_permissions, write_text_secret


def test_write_text_secret_atomic(tmp_path) -> None:
    path = tmp_path / "cookies.txt"
    write_text_secret(path, "SESSDATA=a; bili_jct=b")
    assert path.read_text(encoding="utf-8") == "SESSDATA=a; bili_jct=b"
    assert not path.with_name("cookies.txt.tmp").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX chmod only")
def test_harden_permissions_posix(tmp_path) -> None:
    path = tmp_path / "secret.env"
    path.write_text("x=1", encoding="utf-8")
    os.chmod(path, 0o644)
    assert harden_file_permissions(path) is True
    mode = path.stat().st_mode & 0o777
    assert mode & (stat.S_IRGRP | stat.S_IROTH | stat.S_IWGRP | stat.S_IWOTH) == 0


def test_harden_missing_file(tmp_path) -> None:
    assert harden_file_permissions(tmp_path / "missing.txt") is False


def test_failed_permission_check_keeps_old_file_and_no_staging_data(tmp_path, monkeypatch) -> None:
    path = tmp_path / "保护.txt"
    path.write_text("old", encoding="utf-8")
    monkeypatch.setattr("src.secure_files.private_permissions", lambda p: False, raising=False)
    with pytest.raises(PermissionError):
        write_text_secret(path, "new")
    assert path.read_text(encoding="utf-8") == "old"
    assert list(tmp_path.iterdir()) == [path]


def test_concurrent_writes_leave_one_whole_file(tmp_path) -> None:
    path = tmp_path / "本地配置.json"
    values = [str(i) * 2048 for i in range(32)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda value: write_text_secret(path, value), values))
    assert path.read_text(encoding="utf-8") in values
    assert list(tmp_path.iterdir()) == [path]


def test_unique_staging_preserves_unrelated_tmp(tmp_path) -> None:
    other = tmp_path / "config.tmp"
    other.write_text("other", encoding="utf-8")
    write_text_secret(tmp_path / "config", "replacement")
    assert other.read_text(encoding="utf-8") == "other"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DACL")
def test_windows_replaces_inherited_acl_with_private_acl(tmp_path) -> None:
    from src.secure_files import private_permissions

    path = tmp_path / "本地.json"
    path.write_text("{}", encoding="utf-8")
    assert not private_permissions(path)
    assert harden_file_permissions(path)
    assert private_permissions(path)
    write_text_secret(path, "一")
    assert private_permissions(path)
    write_text_secret(path, "二")
    assert private_permissions(path)
    assert path.read_text(encoding="utf-8") == "二"
