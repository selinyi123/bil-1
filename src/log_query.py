"""从 binggo.log（JSONL）有界读取并按 job_id 过滤。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from src.app_logging import log_dir, log_file
from src.log_redact import redact_obj

DEFAULT_LIMIT = 200
MAX_LIMIT = 500
_MAX_READ_BYTES = 2 * 1024 * 1024  # 单文件最多读尾部 2MB，防爆内存


def clamp_limit(limit: int | None) -> int:
    if limit is None:
        return DEFAULT_LIMIT
    value = int(limit)
    if value < 1 or value > MAX_LIMIT:
        raise ValueError(f"limit 须在 1～{MAX_LIMIT} 之间")
    return value


def iter_log_paths() -> list[Path]:
    """当前文件 + 最近一份备份（若存在）。"""
    current = log_file()
    paths: list[Path] = []
    if current.is_file():
        paths.append(current)
    backup = Path(str(current) + ".1")
    if backup.is_file():
        paths.append(backup)
    return paths


def _read_tail_text(path: Path, *, max_bytes: int = _MAX_READ_BYTES) -> str:
    with path.open("rb") as fh:
        start = max(0, fh.seek(0, 2) - max_bytes)
        fh.seek(max(0, start - 1))
        data = fh.read(max_bytes + int(start > 0))
    if start:
        # 多读前一字节，恰好落在换行后时保留第一条完整记录。
        data = data.partition(b"\n")[2]
    return data.decode("utf-8", errors="replace")


def query_log_lines(
    *,
    job_id: int | None = None,
    limit: int | None = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """返回正序（旧→新）的匹配行。"""
    capped = clamp_limit(limit)
    paths = iter_log_paths()
    # 先查当前文件末尾，够一页即停，返回前再恢复时间顺序。
    collected: list[dict[str, Any]] = []
    for path in paths:
        try:
            text = _read_tail_text(path)
        except OSError:
            continue
        for line in reversed(text.split("\n")):
            if not line:
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    continue
                if job_id is not None and str(row.get("job_id")) != str(job_id):
                    continue
                # 旧版日志可能包含明文，任何返回记录都必须二次脱敏。
                collected.append(redact_obj(row))
            except (ValueError, RecursionError):
                continue
            if len(collected) == capped:
                break
        if len(collected) == capped:
            break
    collected.reverse()
    return {
        "files": [p.name for p in paths],
        "count": len(collected),
        "lines": collected,
        "log_dir": str(log_dir()),
    }
