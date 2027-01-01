"""将各数据源 state 中的「上次专栏/视频」回退为上上个，便于重新触发一键更新流水线。"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts._maintenance import maintenance_args, maintenance_parser
from src.bilibili_client import BilibiliClient
from src.db.models import SourceCheckpointRow
from src.db.session import session_scope
from src.sources.common import opus_link
from src.writer_lock import cli_writer_lock

SOURCES = {
    "DS-1": {"mid": 885439, "type": "video"},
    "DS-2": {"mid": 3546836235193146, "type": "article"},
    "DS-3": {"mid": 100680137, "type": "article"},
    "DS-4": {"mid": 126038161, "type": "article"},
    "DS-5": {"mid": 3546776042736296, "type": "opus"},
    "DS-6": {"mid": 492426375, "type": "opus"},
    "DS-7": {"mid": 226257459, "type": "opus"},
}


def article_url(cv_id: int | str) -> str:
    return f"https://www.bilibili.com/read/cv{cv_id}"


def video_url(bvid: str) -> str:
    return f"https://www.bilibili.com/video/{bvid}"


def main() -> None:
    args = maintenance_args(maintenance_parser(__doc__))
    rows = []
    with BilibiliClient() as client:
        for source_id, cfg in SOURCES.items():
            mid = int(cfg["mid"])
            kind = str(cfg["type"])

            cv_id = None
            if kind == "video":
                referer = f"https://space.bilibili.com/{mid}/video"
                data = client.get_json(
                    "https://api.bilibili.com/x/space/wbi/arc/search",
                    params={
                        "mid": mid,
                        "pn": 1,
                        "ps": 2,
                        "tid": 0,
                        "order": "pubdate",
                        "platform": "web",
                    },
                    wbi=True,
                    referer=referer,
                )
                vlist = (data.get("data") or {}).get("list", {}).get("vlist") or []
                if len(vlist) < 2:
                    raise RuntimeError(f"{source_id}: 视频不足 2 条")
                item = vlist[1]
                container_id = str(item.get("bvid") or "").strip()
                if not container_id:
                    raise RuntimeError(f"{source_id}: 缺少视频编号")
                url = video_url(container_id)
            else:
                articles = client.get_recent_articles(mid, limit=2)
                if len(articles) < 2:
                    raise RuntimeError(f"{source_id}: 专栏不足 2 篇")
                item = articles[1]
                article_id = int(item["id"])
                container_id = str(article_id)
                url = article_url(article_id)
                if kind == "opus":
                    cv_id = str(article_id)
                    opus = client.get_article_detail(article_id).get("opus") or {}
                    container_id = str(opus.get("opus_id") or "").strip()
                    if not container_id:
                        raise RuntimeError(f"{source_id}: cv{cv_id} 无 opus_id")
                    url = opus_link(container_id)
            rows.append(SourceCheckpointRow(
                source_id=source_id, container_id=container_id, container_url=url,
                title=str(item.get("title") or ""), checked_at=int(time.time()), cv_id=cv_id,
            ))

    # 全部目标核实后才写库，避免后一个源出错时留下部分回退。
    with session_scope() as session:
        for row in rows:
            previous = session.get(SourceCheckpointRow, row.source_id)
            old_id = previous.container_id if previous else None
            print(f"{row.source_id}  {old_id or '未记录'} → {row.container_id}")
            if args.apply:
                session.merge(row)
    print(f"{'已写入' if args.apply else '预览'} {len(rows)} 个数据源")


if __name__ == "__main__":
    # 跨进程写者锁：与 Web 任务及其他 CLI 互斥（docs/cli.md）。
    with cli_writer_lock("cli:rollback_ds_containers"):
        main()
