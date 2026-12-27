"""DS-8/9/10 的受控配置读写服务。

Web 控制面只暴露业务字段，不暴露任意文件路径写入：
- DS-8: dynamic_ids（ID/动态链接输入，落盘为规范 ID）
- DS-9: tags（话题名）
- DS-10: 以 entry id 增删外部源；读取时仅暴露 scheme/host 级脱敏标识

DS-10 兼容已有 file:// 源，但 Web 新增 file:// 时仅允许位于 BINGGO_HOME
之下，避免把“数据源配置”退化成浏览器任意本地文件读取能力。直接编辑
config/api_sources.txt 仍保留旧版高级兼容语义。
"""
from __future__ import annotations

import hashlib
import ipaddress
import threading
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit

from src.app_paths import config_dir, user_home
from src.secure_files import write_text_secret
from src.sources.common import normalize_dynamic_id

_DS8_FILE = "manual_dyids.txt"
_DS9_FILE = "topic_tags.txt"
_DS10_FILE = "api_sources.txt"
_MAX_DS8_IDS = 1000
_MAX_DS9_TAGS = 200
_MAX_DS10_SOURCES = 100
_MAX_SOURCE_LENGTH = 4096
_lock = threading.RLock()


def _path(name: str) -> Path:
    return config_dir() / name


def _read_lines(name: str) -> list[str]:
    path = _path(name)
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError):
        # 只有文件不存在才表示空清单。读失败后继续增删会覆盖原来的来源。
        raise OSError(f"无法读取 {name}，请检查文件权限及 UTF-8 编码") from None
    result: list[str] = []
    seen: set[str] = set()
    for raw in lines:
        value = raw.strip()
        if value and value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _write_lines(name: str, values: list[str]) -> None:
    text = "\n".join(values)
    if text:
        text += "\n"
    # URL/代理类配置可能包含 token；三类 source 配置统一走原子写 + 用户权限收紧。
    write_text_secret(_path(name), text)


def _dedupe(values: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


def get_ds8_dynamic_ids() -> list[str]:
    """读取 DS-8，并把历史链接格式规范化为动态 ID 返回。"""
    result: list[str] = []
    for raw in _read_lines(_DS8_FILE):
        dynamic_id = normalize_dynamic_id(raw)
        if dynamic_id:
            result.append(dynamic_id)
    return _dedupe(result)


def set_ds8_dynamic_ids(values: list[str]) -> list[str]:
    if len(values) > _MAX_DS8_IDS:
        raise ValueError(f"DS-8 最多允许 {_MAX_DS8_IDS} 个动态")
    normalized: list[str] = []
    for index, raw in enumerate(values, start=1):
        value = str(raw or "").strip()
        if not value:
            continue
        dynamic_id = normalize_dynamic_id(value)
        if not dynamic_id:
            raise ValueError(f"DS-8 第 {index} 项不是有效的 B 站动态 ID/链接")
        normalized.append(dynamic_id)
    normalized = _dedupe(normalized)
    with _lock:
        _write_lines(_DS8_FILE, normalized)
    return normalized


def get_ds9_tags() -> list[str]:
    return _read_lines(_DS9_FILE)


def set_ds9_tags(values: list[str]) -> list[str]:
    if len(values) > _MAX_DS9_TAGS:
        raise ValueError(f"DS-9 最多允许 {_MAX_DS9_TAGS} 个话题")
    tags: list[str] = []
    for index, raw in enumerate(values, start=1):
        tag = str(raw or "").strip().lstrip("#").rstrip("#").strip()
        if not tag:
            continue
        if len(tag) > 80:
            raise ValueError(f"DS-9 第 {index} 个话题过长（最多 80 字）")
        if any(ch in tag for ch in ("\r", "\n", "\x00")):
            raise ValueError(f"DS-9 第 {index} 个话题包含非法字符")
        tags.append(tag)
    tags = _dedupe(tags)
    with _lock:
        _write_lines(_DS9_FILE, tags)
    return tags


def external_source_id(source: str) -> str:
    return hashlib.sha256(str(source).encode("utf-8")).hexdigest()


def file_source_path(source: str) -> Path:
    parsed = urlsplit(source)
    netloc = parsed.netloc
    raw_path = unquote(parsed.path)
    if not raw_path or raw_path.replace("\\", "/").startswith("//") or "\0" in raw_path:
        raise ValueError("file:// 必须指向本地文件")
    if len(netloc) == 2 and netloc[0].isalpha() and netloc[1] == ":":
        raw_path = netloc + raw_path
    elif netloc:
        raise ValueError("file:// 不支持远程主机")
    elif len(raw_path) >= 3 and raw_path[0] == "/" and raw_path[2] == ":":
        raw_path = raw_path[1:]
    return Path(raw_path)


def require_public_ip(address: str) -> None:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if not ip.is_global or ip.is_multicast or ip.is_reserved or "%" in address:
        raise ValueError("HTTP(S) 外部源仅允许公网地址")


def validate_external_source(source: str, *, web_safe_file: bool = True) -> str:
    value = str(source or "").strip()
    if not value:
        raise ValueError("外部源不能为空")
    if len(value) > _MAX_SOURCE_LENGTH:
        raise ValueError(f"外部源 URL 过长（最多 {_MAX_SOURCE_LENGTH} 字符）")
    if any(ord(ch) < 32 for ch in value):
        raise ValueError("外部源 URL 包含非法控制字符")
    try:
        parsed = urlsplit(value)
    except ValueError:
        raise ValueError("外部源 URL 格式无效") from None
    scheme = parsed.scheme.lower()
    if scheme in {"http", "https"}:
        host = (parsed.hostname or "").lower().rstrip(".")
        if not host:
            raise ValueError("HTTP(S) 外部源缺少主机名")
        if host == "localhost" or host.endswith(".localhost") or "%" in host:
            raise ValueError("HTTP(S) 外部源仅允许公网地址")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass  # 域名在连接前校验全部解析结果。
        else:
            require_public_ip(host)
        try:
            port = parsed.port
        except ValueError:
            raise ValueError("HTTP(S) 外部源端口无效") from None
        if port is not None and not (1 <= port <= 65535):
            raise ValueError("HTTP(S) 外部源端口无效")
        return value
    if scheme == "file":
        path = file_source_path(value)
        if web_safe_file:
            try:
                resolved = path.resolve(strict=False)
                home = user_home().resolve(strict=False)
                resolved.relative_to(home)
            except (OSError, RuntimeError, ValueError):
                raise ValueError("Web 仅允许添加 BINGGO_HOME 目录内的 file:// 数据源") from None
        return value
    raise ValueError("DS-10 仅支持 http://、https:// 或 file:// 数据源")


def _mask_http_source(source: str) -> str:
    """只暴露 origin 级识别信息；path/query/userinfo 均可能携带密钥，不回显。"""
    parsed = urlsplit(source)
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port else ""
    query_marker = "…" if parsed.query else ""
    return urlunsplit((parsed.scheme, f"{host}{port}", "/…", query_marker, ""))


def mask_external_source(source: str) -> str:
    try:
        parsed = urlsplit(source)
        if parsed.scheme in {"http", "https"}:
            return _mask_http_source(source)
        if parsed.scheme == "file":
            return "file://BINGGO_HOME/…"
    except ValueError:
        pass
    return "***"


def get_ds10_sources() -> list[str]:
    return [s for s in _read_lines(_DS10_FILE) if not s.startswith("#")]


def list_ds10_entries() -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    for source in get_ds10_sources():
        kind = source.partition(":")[0].lower()
        entries.append(
            {
                "id": external_source_id(source),
                "kind": kind if kind in {"http", "https", "file"} else "unknown",
                "display": mask_external_source(source),
            }
        )
    return entries


def add_ds10_source(source: str) -> dict[str, str]:
    value = validate_external_source(source, web_safe_file=True)
    with _lock:
        lines = _read_lines(_DS10_FILE)
        if value not in lines:
            if sum(not s.startswith("#") for s in lines) >= _MAX_DS10_SOURCES:
                raise ValueError(f"DS-10 最多允许 {_MAX_DS10_SOURCES} 个外部源")
            lines.append(value)
            _write_lines(_DS10_FILE, lines)
    return {
        "id": external_source_id(value),
        "kind": urlsplit(value).scheme.lower(),
        "display": mask_external_source(value),
    }


def remove_ds10_source(source_id: str) -> bool:
    target = str(source_id or "").strip().lower()
    if len(target) != 64 or any(ch not in "0123456789abcdef" for ch in target):
        return False
    with _lock:
        lines = _read_lines(_DS10_FILE)
        kept = [line for line in lines if line.startswith("#") or external_source_id(line) != target]
        if len(kept) == len(lines):
            return False
        _write_lines(_DS10_FILE, kept)
        return True


def get_ds10_payload() -> dict:
    entries = list_ds10_entries()
    return {"entries": entries, "count": len(entries), "file_scope": "BINGGO_HOME"}


def get_source_settings_payload() -> dict:
    ds8 = get_ds8_dynamic_ids()
    ds9 = get_ds9_tags()
    return {
        "ds8": {"dynamic_ids": ds8, "count": len(ds8)},
        "ds9": {"tags": ds9, "count": len(ds9)},
        "ds10": get_ds10_payload(),
    }
