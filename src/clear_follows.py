"""只清理当前账号有归属证据的超期转发和临时关注，默认预演。"""
from __future__ import annotations

import time
from collections import Counter
from typing import Any

from sqlmodel import select

from src.bilibili_client import BilibiliClient, WriteOutcomeUnknown
from src.db.models import CleanupOwnershipRow
from src.db.session import session_scope

PARTITION_PAGE_SIZE = 50
"""关注分区接口的每页条数：不足一页即视为最后一页。"""

DEFAULT_MAX_DAYS = 30
DEFAULT_PARTITION_NAME = "抽奖临时关注"


def _owned_repost_dynamic_ids(uid: str) -> tuple[set[str], set[str]]:
    with session_scope() as session:
        rows = session.exec(
            select(CleanupOwnershipRow).where(
                CleanupOwnershipRow.uid == uid,
                CleanupOwnershipRow.kind.in_(("repost", "legacy_repost")),
            )
        ).all()
        exact = {r.target_id for r in rows if r.kind == "repost"}
        known_sources = {r.dynamic_id for r in rows if r.kind == "repost"}
        legacy = {r.dynamic_id for r in rows if r.kind == "legacy_repost"}
        return exact, legacy - known_sources


def _owned_partition_members(uid: str, tagid: int) -> set[str]:
    with session_scope() as session:
        return set(session.exec(
            select(CleanupOwnershipRow.target_id).where(
                CleanupOwnershipRow.uid == uid, CleanupOwnershipRow.kind == "follow",
                CleanupOwnershipRow.tagid == tagid,
            )
        ))


def _retire_ownership(uid: str, kind: str, target_id: str) -> None:
    with session_scope() as session:
        row = session.get(CleanupOwnershipRow, (uid, kind, target_id))
        if row is not None:
            session.delete(row)


def _item_dynamic_id(item: dict) -> str:
    """转发动态自身的 id（删除接口用；space feed 中每一条都是独立动态）。"""
    return str(item.get("id_str") or "")


def _item_source_dynamic_id(item: dict) -> str:
    """转发所指向的源动态 id（归属台账用）。

    兼容新版 polymer API（desc.rid / origin 嵌套）与旧版 feed（item.orig）。
    取不到返回空串——归属校验会因此跳过该条（宁可不删，不可误删）。
    """
    modules = item.get("modules") or {}
    if isinstance(modules, list):
        modules = modules[0] if modules else {}
    if isinstance(modules, dict):
        dynamic = modules.get("module_dynamic") or {}
        if isinstance(dynamic, dict):
            desc = dynamic.get("desc") or {}
            if isinstance(desc, dict):
                rid = str(desc.get("rid") or "").strip()
                if rid:
                    return rid
            origin = dynamic.get("origin") or {}
            if isinstance(origin, dict):
                origin_desc = origin.get("desc") or {}
                if isinstance(origin_desc, dict):
                    rid = str(origin_desc.get("dynamic_id") or "").strip()
                    if rid:
                        return rid
                rid = str(origin.get("id_str") or "").strip()
                if rid:
                    return rid
    orig = item.get("orig") or {}
    if isinstance(orig, dict):
        return str(orig.get("id_str") or "").strip()
    return ""


def _item_source_author_uid(item: dict) -> int | None:
    """转发源动态的作者 mid（白名单保护用）；解析失败返回 None。"""
    modules = item.get("modules") or {}
    if isinstance(modules, list):
        modules = modules[0] if modules else {}
    if isinstance(modules, dict):
        dynamic = modules.get("module_dynamic") or {}
        if isinstance(dynamic, dict):
            origin = dynamic.get("origin") or {}
            if isinstance(origin, dict):
                origin_modules = origin.get("modules") or {}
                if isinstance(origin_modules, list):
                    origin_modules = origin_modules[0] if origin_modules else {}
                if isinstance(origin_modules, dict):
                    author = origin_modules.get("module_author") or {}
                    if isinstance(author, dict):
                        try:
                            value = int(author.get("mid") or 0)
                            if value:
                                return value
                        except (TypeError, ValueError):
                            pass
    orig = item.get("orig") or {}
    if isinstance(orig, dict):
        try:
            orig_modules = orig.get("modules") or {}
            author = orig_modules.get("module_author") if isinstance(orig_modules, dict) else None
            value = int(orig.get("uid") or (author.get("mid") if isinstance(author, dict) else 0) or 0)
            if value > 0:
                return value
        except (TypeError, ValueError):
            pass
    return None


def _item_is_repost(item: dict) -> bool:
    """明确给出空间动态类型时优先采用该字段。"""
    if "type" in item:
        return item["type"] == "DYNAMIC_TYPE_FORWARD"
    modules = item.get("modules") or {}
    if isinstance(modules, list):
        modules = modules[0] if modules else {}
    if not isinstance(modules, dict):
        return False
    dynamic = modules.get("module_dynamic") or {}
    if not isinstance(dynamic, dict):
        return False
    desc = dynamic.get("desc") or {}
    if not isinstance(desc, dict):
        return False
    try:
        return int(desc.get("type") or 0) == 1
    except (TypeError, ValueError):
        return False


def _item_pub_ts(item: dict) -> int:
    modules = item.get("modules") or {}
    if isinstance(modules, list):
        modules = modules[0] if modules else {}
    if not isinstance(modules, dict):
        return 0
    author = modules.get("module_author") or {}
    if not isinstance(author, dict):
        return 0
    try:
        value = int(author.get("pub_ts") or 0)
        return value or 0
    except (TypeError, ValueError):
        return 0


def _resolve_partition_name(partition_name: str | None) -> str:
    """解析清理使用的分区名。

    `partition_name` 未显式提供（None/空）时，自动沿用 participate_enhance.json
    中已启用的 partition.name；显式提供的值（含默认分区名）原样使用，不被
    配置重定向。配置读取失败时 fail-soft 回退默认名。
    """
    if partition_name is not None and str(partition_name).strip():
        # 显式指定（含显式传默认名）：以调用方为准，不咨询配置
        return str(partition_name).strip()
    try:
        from src.participate_enhance import load_participate_enhance

        partition = load_participate_enhance().get("partition") or {}
        if isinstance(partition, dict) and partition.get("enabled"):
            configured = str(partition.get("name") or "").strip()
            if configured:
                return configured
    except (OSError, ValueError, TypeError):
        pass
    return DEFAULT_PARTITION_NAME


def clear_follows(
    client: BilibiliClient,
    *,
    max_days: int = DEFAULT_MAX_DAYS,
    delete_dynamic: bool = True,
    white_list: str = "",
    partition_name: str | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """清理超期转发动态（仅限 Binggo 创建）与关注分区。

    dry_run 默认 True：真实删除/取关必须显式传 dry_run=False。
    未显式提供 partition_name 时会沿用参与增强配置中已启用的分区名称。
    返回键包含：scanned / deleted / unfollowed / skipped / skipped_unowned /
    skipped_whitelist / partition_name / max_days / delete_dynamic / dry_run。
    """
    # 防御：max_days 下限 1 天，避免 0/负数导致全量删除
    try:
        max_days = max(1, int(max_days))
    except (TypeError, ValueError):
        max_days = DEFAULT_MAX_DAYS
    partition_name = _resolve_partition_name(partition_name)
    account_uid = str(client.login_uid or "")
    if not account_uid:
        raise RuntimeError("无法确认清理账号")
    dry_run = dry_run is not False
    now = int(time.time())
    parts = [part.strip() for part in white_list.replace("，", ",").split(",") if part.strip()]
    if any(not part.isdecimal() or int(part) <= 0 for part in parts):
        raise ValueError("白名单只能填写正整数 UID，并用逗号分隔")
    white_uids = {int(part) for part in parts}
    result: dict[str, Any] = {
        "scanned": 0,
        "deleted": 0,
        "unfollowed": 0,
        "skipped": 0,
        "skipped_unowned": 0,
        "skipped_unowned_follows": 0,
        "skipped_whitelist": 0,
        "partial": False,
        "failed": 0,
        "outcome_unknown": False,
        "partition_name": partition_name,
        "max_days": max_days,
        "delete_dynamic": bool(delete_dynamic),
        "dry_run": bool(dry_run),
    }

    def apply_cleanup(kind: str, target: str, dynamic_id: str = "") -> None:
        counter = "deleted" if dynamic_id else "unfollowed"
        if dry_run:
            result[counter] += 1
            return
        try:
            ok = client.delete_dynamic(dynamic_id) if dynamic_id else client.cancel_attention(int(target))
        except WriteOutcomeUnknown:
            result["outcome_unknown"] = True
            ok = False
        if ok:
            result[counter] += 1
            _retire_ownership(account_uid, kind, target)
        else:
            result["failed"] += 1

    # 先读完整快照。旧记录仅在扫描完整且同源唯一时才允许兼容匹配。
    if delete_dynamic:
        exact_ids, legacy_source_ids = _owned_repost_dynamic_ids(account_uid)
        offset = ""
        snapshot: dict[str, dict] = {}
        complete = False
        for _ in range(20):
            data = client.get_my_space_feed(offset)
            if not data:
                break
            items = data.get("items")
            if not isinstance(items, list):
                break
            result["scanned"] += len(items)
            for item in items:
                if not isinstance(item, dict):
                    continue
                dynamic_id = _item_dynamic_id(item)
                if not dynamic_id or not _item_is_repost(item):
                    result["skipped"] += 1
                    continue
                snapshot[dynamic_id] = item
            if not data.get("has_more"):
                complete = data.get("has_more") is False
                break
            next_offset = str(data.get("offset") or "")
            if not next_offset or next_offset == offset:
                break
            offset = next_offset

        result["partial"] = not complete
        source_counts = Counter(_item_source_dynamic_id(item) for item in snapshot.values())
        for dynamic_id, item in snapshot.items():
            source_id = _item_source_dynamic_id(item)
            pub_ts = _item_pub_ts(item)
            author_uid = _item_source_author_uid(item)
            if dynamic_id in exact_ids:
                kind, target = "repost", dynamic_id
            elif complete and source_id in legacy_source_ids and source_counts[source_id] == 1:
                kind, target = "legacy_repost", source_id
            else:
                result["skipped_unowned"] += 1
                result["skipped"] += 1
                continue
            if white_uids and (author_uid is None or author_uid in white_uids):
                result["skipped_whitelist"] += 1
                result["skipped"] += 1
            elif pub_ts <= 0 or now - pub_ts <= max_days * 86400:
                result["skipped"] += 1
            else:
                apply_cleanup(kind, target, dynamic_id)

    # 分区里的手动关注、旧版本未确认新增的关注均不取关。
    tags = client.get_relation_tags()
    if tags is None:
        result["partial"] = True
    for tag in tags or []:
        if not isinstance(tag, dict):
            continue
        if str(tag.get("name")) != partition_name:
            continue
        try:
            tagid = int(tag.get("tagid"))
        except (TypeError, ValueError):
            continue
        # 先把分区成员分页读完，再执行取关。
        # 边翻页边取关会让分区集合在遍历过程中收缩：删掉第 1 页后，原本的
        # 第 2 页成员会补位成新的第 1 页，而循环已经在请求 pn=2 —— 于是整批
        # 成员被静默跳过。更隐蔽的是 dry_run 分支不产生删除，集合不收缩，
        # 因此预演结果与真实执行结果不一致，预演反而给出错误的预期。
        member_uids: list[int] = []
        seen: set[int] = set()
        for pn in range(1, 101):
            page = client.get_partition_uids(tagid, pn=pn)
            if page is None:
                result["partial"] = True
                break
            if not page:
                break
            before = len(seen)
            for uid in page:
                if uid not in seen:
                    seen.add(uid)
                    member_uids.append(uid)
            if len(page) < PARTITION_PAGE_SIZE:
                break
            if len(seen) == before:
                result["partial"] = True
                break
        else:
            result["partial"] = True

        owned = _owned_partition_members(account_uid, tagid)
        for uid in member_uids:
            if uid in white_uids:
                result["skipped"] += 1
                continue
            if str(uid) not in owned:
                result["skipped_unowned_follows"] += 1
                result["skipped"] += 1
                continue
            apply_cleanup("follow", str(uid))

    return result
