from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from threading import Event
from typing import Any

from src.bilibili_client import BilibiliClient
from src.clear_follows import CleanupPlan, clear_follows

_CHECKPOINT_ROWS = 128


def _retention_priority(row: dict[str, Any]) -> int:
    if row["status"] == "unknown":
        return 2
    if row["status"] == "failed" or row.get("receipt_incomplete"):
        return 1
    return 0


@dataclass(slots=True)
class CleanupPreview:
    ref: str = field(repr=False)
    job_id: int
    plan: CleanupPlan | None = field(default=None, repr=False)

    def remember(self, plan: CleanupPlan) -> None:
        if plan.targets:
            self.plan = plan


_BLOCKED = {
    "preview_required": "请先预演并核对清单",
    "preview_invalid": "清单已使用或已失效，请重新预演",
    "expired": "清单已过期，请重新预演",
    "account_changed": "清理账号已变化，请核对账号后重新预演",
    "partition_changed": "关注分区已变化，请刷新配置后重新预演",
    "options_changed": "清理条件或白名单已变化，请重新预演",
    "incomplete_scan": "未能完整读取动态或分区成员，请重新预演",
    "targets_changed": "清单有变化，请核对差异后重新预演",
    "checkpoint_failed": "未能保存下一项清理记录，已停止发送请求。请检查本机磁盘和写入权限",
}


def _message(result: dict[str, Any]) -> str:
    if result["cancelled"]:
        if result["dry_run"]:
            return "预演已取消，未执行清理"
        prefix = "清理已停止"
    elif reason := result["blocked_reason"]:
        detail = _BLOCKED.get(reason, "无法核实清理清单，请重新预演")
        if reason == "incomplete_scan":
            detail = {
                "feed": "未能完整读取动态。请检查网络或仅勾选「取关临时关注」后重新预演",
                "members": "未能完整读取关注分区。请核对分区或仅勾选「删除超期转发」后重新预演",
                "ownership": "未能读取本机归属记录，请检查数据库后重新预演",
            }.get(result.get("incomplete_source"), detail)
        if not (result["deleted"] or result["unfollowed"] or result["failed"]):
            return f"未执行清理。{detail}"
        prefix = f"清理已停止。{detail}"
    elif result["dry_run"]:
        if not (result["deleted"] or result["unfollowed"]):
            return "没有符合条件的转发或临时关注，未执行清理"
        return f"预演完成。预计删除 {result['deleted']} 条转发，取关 {result['unfollowed']} 人。尚未执行"
    else:
        prefix = "清理结束"
    message = f"{prefix}。已删除 {result['deleted']} 条转发，已取关 {result['unfollowed']} 人"
    unknown = sum(row["status"] == "unknown" for row in result["items"])
    if result["failed"] > unknown:
        message += f"，失败 {result['failed'] - unknown} 项"
    if unknown:
        message += f"，{unknown} 项结果待核实，请先到 B 站确认"
    if result["receipt_incomplete"] and result["blocked_reason"] != "checkpoint_failed":
        message += "。本机归属记录更新不完整，请勿重复提交"
    return message


def run_cleanup(
    client: BilibiliClient,
    params: dict[str, Any],
    preview: CleanupPreview | None,
    cancel: Event | None,
    progress: Callable[..., None],
) -> dict[str, Any]:
    dry_run = params.get("dry_run") is not False
    progress(step=0, total=1, message="正在读取清理清单…" if dry_run else "正在重新核对清单，一致后才会执行…")

    counts: Counter[str] = Counter()
    recorded: list[dict[str, Any]] = []

    def before_write(previous: dict[str, Any] | None, pending: dict[str, Any]) -> None:
        assert preview and preview.plan
        plan = preview.plan
        if previous:
            counts["done"] += 1
            counts[previous["action"] if previous["status"] == "confirmed" else "failed"] += 1
            if previous["status"] == "unknown":
                counts["unknown"] += 1
            if previous.get("receipt_incomplete"):
                counts["incomplete"] += 1
            recorded.append(previous)
            if len(recorded) >= _CHECKPOINT_ROWS:
                recorded.remove(min(recorded, key=_retention_priority))
        done, total = counts["done"], len(plan.targets)
        progress(
            step=done, total=total, message=f"清单已核对，正在清理。已处理 {done} / {total} 项",
            require_saved=True,
            result_patch={
                "account_uid": plan.account_uid, "partition_name": plan.partition_name,
                "partition_tagid": plan.partition_tagid, "preview_job_id": preview.job_id, "dry_run": False,
                "delete_dynamic": plan.delete_dynamic, "unfollow": plan.unfollow, "max_days": plan.max_days,
                "deleted": counts["delete"], "unfollowed": counts["unfollow"], "failed": counts["failed"],
                "receipt_incomplete": bool(counts["incomplete"]), "outcome_unknown": bool(counts["unknown"]),
                "unknown_count": counts["unknown"],
                "items": [*recorded, pending], "item_count": done + 1, "_truncated": done > len(recorded),
            },
        )

    result = clear_follows(
        client,
        dry_run=dry_run,
        max_days=params.get("max_days", 30),
        delete_dynamic=params.get("delete_dynamic", True),
        unfollow=params.get("unfollow", True),
        white_list=params.get("white_list") or "",
        expected_partition=params.get("expected_partition"),
        cancel_event=cancel,
        plan=preview.plan if preview and not dry_run else None,
        on_plan=preview.remember if preview and dry_run else None,
        before_write=before_write,
    )
    if not dry_run:
        if preview:
            result["preview_job_id"] = preview.job_id
        elif params.get("preview_id") and result["blocked_reason"] == "preview_required":
            result["blocked_reason"] = "preview_invalid"
    if (result["failed"] or result["blocked_reason"] or result["cancelled"]) and (result["deleted"] or result["unfollowed"]):
        result["partial_failure"] = True
    message = _message(result)
    if dry_run:
        progress(step=1, total=1, message=message)
    return {
        "ok": not (result["failed"] or result["blocked_reason"] or result["cancelled"]),
        "cancelled": result["cancelled"],
        "message": message,
        "result": result,
        "log": message,
    }
