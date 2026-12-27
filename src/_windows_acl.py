"""Windows 凭据文件只允许本进程用户访问，不继承上级目录的访问规则。"""
from __future__ import annotations

import ctypes as ct
import msvcrt
import os
from contextlib import contextmanager
from ctypes.wintypes import BOOL, DWORD, HANDLE, LPVOID, LPWSTR
from functools import cache
from pathlib import Path

_adv = ct.WinDLL("advapi32", use_last_error=True)
_kernel = ct.WinDLL("kernel32", use_last_error=True)
_kernel.CreateFileW.restype = HANDLE
_kernel.LocalFree.restype = LPVOID
_DACL = 4
_PROTECTED_DACL = 0x80000000


class _SecurityAttributes(ct.Structure):
    _fields_ = [("length", DWORD), ("descriptor", LPVOID), ("inherit", BOOL)]


def _check(ok: int) -> None:
    if not ok:
        raise ct.WinError(ct.get_last_error())


@cache
def _private_sddl() -> str:
    token = HANDLE()
    # TOKEN_QUERY, TokenUser. TOKEN_USER 首字段为 SID 指针。
    _check(_adv.OpenProcessToken(HANDLE(-1), 8, ct.byref(token)))
    try:
        user = ct.create_string_buffer(256)
        _check(_adv.GetTokenInformation(token, 1, user, len(user), ct.byref(DWORD())))
        sid = LPWSTR()
        _check(_adv.ConvertSidToStringSidW(LPVOID.from_buffer(user), ct.byref(sid)))
        try:
            return f"D:P(A;;FA;;;{sid.value})"
        finally:
            _kernel.LocalFree(sid)
    finally:
        _kernel.CloseHandle(token)


@contextmanager
def _descriptor():
    sd = LPVOID()
    _check(_adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        _private_sddl(), 1, ct.byref(sd), None,
    ))
    try:
        yield sd
    finally:
        _kernel.LocalFree(sd)


def create_private(path: Path) -> int:
    with _descriptor() as sd:
        attrs = _SecurityAttributes(ct.sizeof(_SecurityAttributes), sd, False)
        # GENERIC_WRITE, 独占 CREATE_NEW。文件从创建起就不允许其他用户打开。
        handle = _kernel.CreateFileW(str(path), 0x40000000, 0, ct.byref(attrs), 1, 0x80, None)
        _check(handle != HANDLE(-1).value)
    try:
        return msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
    except OSError:
        _kernel.CloseHandle(HANDLE(handle))
        path.unlink(missing_ok=True)
        raise


def protect(path: Path) -> None:
    with _descriptor() as sd:
        _check(_adv.SetFileSecurityW(str(path), DWORD(_PROTECTED_DACL | _DACL), sd))


def _as_sddl(sd) -> str:
    actual = LPWSTR()
    _check(_adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(
        sd, 1, _DACL, ct.byref(actual), None,
    ))
    try:
        return actual.value
    finally:
        _kernel.LocalFree(actual)


@cache
def _canonical_private_sddl() -> str:
    # Windows 会将部分 SID 输出为别名，期望值也走同一转换。
    with _descriptor() as expected:
        return _as_sddl(expected)


def is_private(path: Path) -> bool:
    # 只接受一个显式用户 ACE。更长或无法读取的 ACL 一律视为未核实。
    sd = ct.create_string_buffer(512)
    _check(_adv.GetFileSecurityW(str(path), _DACL, sd, len(sd), ct.byref(DWORD())))
    return _as_sddl(sd) == _canonical_private_sddl()
