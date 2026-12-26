"""清理依据只来自已确认的单个动作，和整场参与是否成功无关。"""
from __future__ import annotations

from sqlmodel import Session

from src.db.models import CleanupOwnershipRow


def record_ownership(
    session: Session, uid: str, dynamic_id: str, actions: list[dict], *, legacy: bool = False,
) -> None:
    if not uid or not dynamic_id:
        return
    for action in actions:
        if not isinstance(action, dict):
            continue
        extra = action.get("extra", {})
        if not isinstance(extra, dict):
            continue
        if action.get("action") == "repost":
            if not legacy and (action.get("ok") is True or extra.get("outcome_unknown")):
                old = session.get(CleanupOwnershipRow, (uid, "legacy_repost", dynamic_id))
                if old is not None:
                    session.delete(old)
            if action.get("ok") is not True:
                continue
            created = extra.get("created_dynamic_id")
            detail = action.get("detail")
            if isinstance(created, str) and created.strip() and created.strip() != dynamic_id:
                session.merge(CleanupOwnershipRow(
                    uid=uid, kind="repost", target_id=created.strip(), dynamic_id=dynamic_id,
                ))
            elif legacy and not extra and isinstance(detail, str) and detail.strip() and "已转发" not in detail:
                session.merge(CleanupOwnershipRow(
                    uid=uid, kind="legacy_repost", target_id=dynamic_id, dynamic_id=dynamic_id,
                ))
        elif action.get("action") == "follow" and action.get("ok") is True and extra.get("newly_followed") is True:
            target, tagid = extra.get("followed_uid"), extra.get("tagid")
            if type(target) is not int or target <= 0:
                continue
            if extra.get("partitioned") is True and type(tagid) is int and tagid > 0:
                session.merge(CleanupOwnershipRow(
                    uid=uid, kind="follow", target_id=str(target), dynamic_id=dynamic_id, tagid=tagid,
                ))
            else:
                old = session.get(CleanupOwnershipRow, (uid, "follow", str(target)))
                if old is not None:
                    session.delete(old)
