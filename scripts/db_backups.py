"""不启动控制台，列出本机数据库快照或对指定编号做恢复演练。"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.db.backups import BackupError, list_backups
from src.db.recovery import rehearse_backup


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--rehearse", metavar="ID", help="只在临时副本上演练，不替换工作库")
    args = parser.parse_args()
    try:
        if args.rehearse is None:
            result = [asdict(info) for info in list_backups()]
        else:
            result = asdict(rehearse_backup(args.rehearse))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except BackupError as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
