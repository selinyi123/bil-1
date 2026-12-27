"""本地维护命令共用的预览开关与目标库检查。"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from contextlib import closing

from src.db.engine import db_path
from src.db.schema import SCHEMA_VERSION


def maintenance_parser(description: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=description, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="仅预览影响（默认）")
    mode.add_argument("--apply", action="store_true", help="执行并写入当前本地库")
    return parser


def maintenance_args(parser: argparse.ArgumentParser) -> argparse.Namespace:
    args = parser.parse_args()
    path = db_path().resolve()
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
            version = conn.execute("SELECT version FROM schema_meta WHERE id = 1").fetchone()
    except sqlite3.Error:
        parser.error(f"无法读取目标库，请核对数据目录并先启动控制台初始化 {path}")
    if version != (SCHEMA_VERSION,):
        parser.error(f"目标库版本不匹配，已停止维护 {path}")
    mode = "执行" if args.apply else "预览，添加 --apply 才写入"
    print(f"{mode} · 本机共享库 {path}", file=sys.stderr)
    return args
