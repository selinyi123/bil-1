"""参与活动：互动/转发执行五项操作，预约执行关注 + 预约。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.bilibili_client import BilibiliClient
from src.fetch_activity_info import ENRICHED_OUTPUT_PATH
from src.participation import participate_activity
from src.sources.common import load_previous_output
from src.writer_lock import cli_writer_lock

SUPPORTED_TYPES = {"互动抽奖", "转发抽奖", "预约抽奖"}


def _lookup_lottery_type(dynamic_id: str) -> str:
    payload = load_previous_output(ENRICHED_OUTPUT_PATH)
    if not payload:
        raise RuntimeError(f"未找到活动库: {ENRICHED_OUTPUT_PATH}")
    for item in payload.get("activities") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("dynamic_id") or "") != dynamic_id:
            continue
        lottery_type = str(item.get("lottery_type") or "")
        if lottery_type in SUPPORTED_TYPES:
            return lottery_type
    raise RuntimeError(
        f"未找到活动 {dynamic_id} 的类型信息，请先运行一键更新或维护脚本补全活动库"
    )


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except (AttributeError, OSError, ValueError):
            pass

    parser = argparse.ArgumentParser(description="参与抽奖活动")
    parser.add_argument("dynamic_id", help="动态 ID")
    args = parser.parse_args()

    try:
        lottery_type = _lookup_lottery_type(args.dynamic_id)
    except RuntimeError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    from src.participate_enhance import bind_account_enhance

    with BilibiliClient() as client, bind_account_enhance(client.login_uid):
        result = participate_activity(
            client,
            dynamic_id=args.dynamic_id,
            lottery_type=lottery_type,
            persist=True,
        )

    print(json.dumps(result.to_dict(), ensure_ascii=False))
    return 0 if result.status == "joined" else 1


if __name__ == "__main__":
    # 跨进程写者锁：与 Web 任务及其他 CLI 互斥（docs/cli.md）。
    with cli_writer_lock("cli:participate"):
        raise SystemExit(main())
