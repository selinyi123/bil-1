"""按本次预演确认的账号、分区、归属和目标清理，默认只读。"""
from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from threading import Event
from typing import Any, Literal

import httpx
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import delete, select

from src.bilibili_client import BilibiliClient
from src.db.models import CleanupOwnershipRow
from src.db.session import session_scope
from src.lottery_actions import FOLLOWING_ATTRIBUTES
from src.sources.common import is_valid_dynamic_id

PARTITION_PAGE_SIZE = 50
MAX_PARTITION_MEMBERS = 5000
MAX_FEED_PAGES = 200
DEFAULT_MAX_DAYS = 30
DEFAULT_PARTITION_NAME = "抽奖临时关注"
PLAN_TTL_SECONDS = 300
BeforeCleanupWrite = Callable[[dict[str, Any] | None, dict[str, Any]], None]
_BIDI_CONTROLS = str.maketrans("", "", "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


@dataclass(frozen=True, slots=True)
class _Ownership:
    kind: str
    target_id: str
    dynamic_id: str
    tagid: int | None


@dataclass(frozen=True, slots=True)
class _Item:
    status: Literal["planned", "protected", "skipped"]
    reason: str
    uid: str = ""
    dynamic_id: str = ""
    source_dynamic_id: str = ""
    evidence: _Ownership | None = None
    published_at: int = 0
    name: str = field(default="", compare=False)
    relation_mtime: int = 0

    def public(self, status: str = "", reason: str = "") -> dict[str, Any]:
        result = {
            "action": "delete" if self.dynamic_id else "unfollow",
            "status": status or self.status,
            "reason": reason or self.reason,
        }
        if self.uid:
            result["uid"] = self.uid
            if self.name:
                result["name"] = self.name
        if self.dynamic_id:
            result["dynamic_id"] = self.dynamic_id
            if self.published_at > 0:
                result["published_at"] = self.published_at
        if self.source_dynamic_id:
            result["source_dynamic_id"] = self.source_dynamic_id
        if self.relation_mtime:
            result["relation_mtime"] = self.relation_mtime
        return result


@dataclass(frozen=True, slots=True)
class CleanupPlan:
    """只交给服务端的一次性令牌存储。任务回执不含此对象。"""

    account_uid: str
    partition_name: str
    partition_tagid: str
    max_days: int
    delete_dynamic: bool
    unfollow: bool
    white_uids: frozenset[str]
    targets: tuple[_Item, ...]
    expires_at: int
    deadline: float

    def expired(self) -> bool:
        return time.monotonic() >= self.deadline or time.time() >= self.expires_at


def _ownership(uid: str) -> dict[tuple[str, str], _Ownership]:
    with session_scope() as session:
        rows = session.exec(select(CleanupOwnershipRow).where(CleanupOwnershipRow.uid == uid))
        return {
            (row.kind, row.target_id): _Ownership(row.kind, row.target_id, row.dynamic_id, row.tagid)
            for row in rows
        }


def _retire_ownership(uid: str, evidence: _Ownership) -> bool:
    row = CleanupOwnershipRow
    with session_scope() as session:
        result = session.exec(delete(row).where(
            row.uid == uid, row.kind == evidence.kind, row.target_id == evidence.target_id,
            row.dynamic_id == evidence.dynamic_id, row.tagid == evidence.tagid,
        ))
        return result.rowcount == 1


def _mapping(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _modules(item: dict, name: str) -> list[dict]:
    modules = item.get("modules")
    parts = modules if isinstance(modules, list) else [modules]
    return [part[name] for part in parts if isinstance(part, dict) and isinstance(part.get(name), dict)]


def _module(item: dict, name: str) -> dict:
    matches = _modules(item, name)
    return matches[0] if len(matches) == 1 else {}


def _identifier(value: Any) -> str:
    return str(value).strip() if type(value) in (str, int) and value else ""


def _positive_int(value: Any) -> int:
    text = _identifier(value)
    return int(text) if text.isascii() and text.isdecimal() and len(text) <= 20 else 0


def _item_dynamic_id(item: dict) -> str:
    return _identifier(item.get("id_str"))


def _item_source_ids(item: dict) -> set[str]:
    dynamic = _module(item, "module_dynamic")
    origin = _mapping(dynamic.get("origin"))
    return {
        _identifier(_mapping(dynamic.get("desc")).get("rid")),
        _identifier(_mapping(origin.get("desc")).get("dynamic_id")),
        _identifier(origin.get("id_str")),
        _identifier(_mapping(item.get("orig")).get("id_str")),
    } - {""}


def _name(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.translate(_BIDI_CONTROLS).split())[:64]
    return text.encode("utf-8", "replace").decode("utf-8")


def _item_source_author(item: dict) -> tuple[str, str]:
    origin = _mapping(_module(item, "module_dynamic").get("origin"))
    orig = _mapping(item.get("orig"))
    authors = _modules(origin, "module_author") + _modules(orig, "module_author")
    uids = {_positive_int(part[key]) for part in [origin, orig, *authors] for key in ("uid", "mid") if key in part}
    if len(uids) != 1 or 0 in uids:
        return "", ""
    uid = uids.pop()
    name = next((_name(a.get("name")) for a in authors if _positive_int(a.get("mid")) == uid), "")
    return str(uid), name


def _item_is_repost(item: dict) -> bool:
    if "type" in item:
        return item["type"] == "DYNAMIC_TYPE_FORWARD"
    desc = _mapping(_module(item, "module_dynamic").get("desc"))
    return _positive_int(desc.get("type")) == 1


def _item_pub_ts(item: dict) -> int:
    return _positive_int(_module(item, "module_author").get("pub_ts"))


def _resolve_partition_name(partition_name: str | None, account_uid: int | None = None) -> str:
    """显式参数优先，未指定时采用执行账号的已保存分区。读取失败不得改清其他分区。"""
    if partition_name is not None and str(partition_name).strip():
        return str(partition_name).strip()
    from src.participate_enhance import account_enhance, load_participate_enhance

    config = account_enhance(account_uid) if account_uid is not None else load_participate_enhance()
    partition = config.get("partition") or {}
    if partition.get("enabled"):
        return str(partition.get("name") or "").strip() or DEFAULT_PARTITION_NAME
    return DEFAULT_PARTITION_NAME


@dataclass(frozen=True, slots=True)
class _Repost:
    source: str
    author: str
    published_at: int
    name: str
    conflicting_source: bool


def _scan_reposts(client: BilibiliClient, cancel: Event) -> tuple[dict[str, _Repost], int, int, bool]:
    posts: dict[str, _Repost] = {}
    scanned = skipped = 0
    offset = ""
    offsets = {offset}
    seen: set[str] = set()
    for _ in range(MAX_FEED_PAGES):
        if cancel.is_set():
            break
        data = client.get_my_space_feed(offset)
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            break
        scanned += len(data["items"])
        for item in data["items"]:
            if not isinstance(item, dict):
                return posts, scanned, skipped, False
            did = _item_dynamic_id(item)
            if not _positive_int(did) or str(int(did)) != did or did in seen:
                return posts, scanned, skipped, False
            seen.add(did)
            authors = _modules(item, "module_author")
            if len(authors) > 1 or len(_modules(item, "module_dynamic")) > 1:
                return posts, scanned, skipped, False
            if any(_positive_int(author["mid"]) != client.login_uid for author in authors if "mid" in author):
                return posts, scanned, skipped, False
            dynamic = _module(item, "module_dynamic")
            desc = _mapping(dynamic.get("desc"))
            sources = _item_source_ids(item)
            if not _item_is_repost(item):
                if (item.get("orig") or dynamic.get("origin") or _positive_int(desc.get("type")) == 1
                        or (sources and not item.get("type") and not _positive_int(desc.get("type")))):
                    return posts, scanned, skipped, False
                skipped += 1
                continue
            if "type" in desc and _positive_int(desc["type"]) != 1:
                return posts, scanned, skipped, False
            uid, name = _item_source_author(item)
            source = next(iter(sources)) if len(sources) == 1 else ""
            posts[did] = _Repost(source, uid, _item_pub_ts(item), name, len(sources) > 1)
        if data.get("has_more") is False:
            return posts, scanned, skipped, True
        offset = _identifier(data.get("offset"))
        if not data["items"] or data.get("has_more") is not True or offset in offsets:
            break
        offsets.add(offset)
    return posts, scanned, skipped, False


@dataclass(frozen=True, slots=True)
class _Member:
    name: str
    mtime: int


def _scan_members(client: BilibiliClient, name: str, cancel: Event) -> tuple[str, dict[str, _Member], bool]:
    tags = client.get_relation_tags()
    if not isinstance(tags, list) or any(not isinstance(t, dict) or not isinstance(t.get("name"), str) for t in tags):
        return "", {}, False
    matches = [tag for tag in tags if tag["name"] == name]
    if not matches:
        return "", {}, True
    tagid = str(_positive_int(matches[0].get("tagid")))
    if len(matches) != 1 or tagid == "0" or sum(_positive_int(t.get("tagid")) == int(tagid) for t in tags) != 1:
        return "", {}, False
    members: dict[str, _Member] = {}
    totals = {str(matches[0]["count"])} if "count" in matches[0] else set()
    for pn in range(1, MAX_PARTITION_MEMBERS // PARTITION_PAGE_SIZE + 2):
        if cancel.is_set():
            break
        data = client.get_partition_members(int(tagid), pn=pn)
        meta = _mapping(data)
        page = meta.get("items") if isinstance(data, dict) else data
        paging = meta.get("page", {})
        if not isinstance(page, list) or not isinstance(paging, dict) or len(page) > PARTITION_PAGE_SIZE:
            break
        if len(members) + len(page) > MAX_PARTITION_MEMBERS:
            break
        for obj, field in ((meta, "total"), (meta, "count"), (paging, "count"), (paging, "total")):
            if field in obj:
                totals.add(str(obj[field]))
        if len(totals) > 1 or ("has_more" in meta and type(meta["has_more"]) is not bool):
            break
        if any(_positive_int(obj[key]) != pn for obj, key in ((meta, "pn"), (paging, "num")) if key in obj):
            break
        if meta.get("has_more") and len(page) < PARTITION_PAGE_SIZE:
            break
        for member in page:
            uid = str(_positive_int(_mapping(member).get("mid")))
            if uid == "0" or uid in members:
                return tagid, members, False
            member_tags = member.get("tag")
            if member_tags is not None and (not isinstance(member_tags, list) or tagid not in {str(t) for t in member_tags}):
                return tagid, members, False
            if "attribute" in member and str(member["attribute"]) not in FOLLOWING_ATTRIBUTES:
                return tagid, members, False
            mtime = _positive_int(member.get("mtime"))
            if "mtime" in member and not mtime:
                return tagid, members, False
            members[uid] = _Member(_name(member.get("uname")), mtime)
        if (len(page) < PARTITION_PAGE_SIZE or meta.get("has_more") is False
                or (len(members) == MAX_PARTITION_MEMBERS and totals and not meta.get("has_more"))):
            return tagid, members, not totals or totals == {str(len(members))}
    return tagid, members, False


def _classify(
    posts: dict[str, _Repost], members: dict[str, _Member], tagid: str, owned: dict[tuple[str, str], _Ownership],
    white: frozenset[str], max_days: int, complete_feed: bool,
) -> tuple[_Item, ...]:
    items: list[_Item] = []
    cutoff = int(time.time()) - max_days * 86400
    counts = Counter(post.source for post in posts.values())
    exact_sources = {entry.dynamic_id for entry in owned.values() if entry.kind == "repost"}
    for did, post in posts.items():
        source = post.source
        proof = owned.get(("repost", did))
        legacy = owned.get(("legacy_repost", source)) if source and source not in exact_sources else None
        if not proof and legacy and complete_feed and not counts[""] and counts[source] == 1:
            proof = legacy
        if proof and not is_valid_dynamic_id(did):
            status, reason = "skipped", "invalid_target"
        elif post.conflicting_source:
            status, reason = "skipped", "ambiguous_source"
        elif not proof or (source and proof.dynamic_id != source) or proof.dynamic_id == did:
            status, reason = "skipped", "ambiguous_source" if legacy else "unowned"
        elif white and (not post.author or post.author in white):
            status, reason = "protected", "whitelist" if post.author else "unknown_author"
        elif post.published_at <= 0 or post.published_at >= cutoff:
            status, reason = "skipped", "unknown_time" if post.published_at <= 0 else "not_expired"
        else:
            status, reason = "planned", "exact_repost" if proof.kind == "repost" else "legacy_repost"
        source_member = members.get(post.author)
        name = post.name or (source_member.name if source_member else "")
        items.append(_Item(status, reason, post.author, did, source, proof, post.published_at, name=name))

    for uid, member in members.items():
        proof = owned.get(("follow", uid))
        if uid in white:
            status, reason = "protected", "whitelist"
        elif not proof or str(proof.tagid) != tagid:
            status, reason = "skipped", "unowned"
        else:
            status, reason = "planned", "owned_follow"
        items.append(_Item(status, reason, uid, source_dynamic_id=proof.dynamic_id if proof else "",
                           evidence=proof, name=member.name, relation_mtime=member.mtime))
    return tuple(items)


def _write_one(client: BilibiliClient, item: _Item, account_uid: str) -> dict[str, Any]:
    assert item.evidence is not None
    try:
        ok = client.delete_dynamic(item.dynamic_id) if item.dynamic_id else client.cancel_attention(int(item.uid))
    except Exception:
        ok = None
    if ok is False:
        return item.public("failed", "rejected")
    if ok is not True:
        return item.public("unknown", "outcome_unknown")
    receipt = item.public("confirmed")
    try:
        retired = _retire_ownership(account_uid, item.evidence)
    except Exception:
        retired = False
    if not retired:
        receipt["receipt_incomplete"] = True
    return receipt


def _execute_plan(
    client: BilibiliClient, plan: CleanupPlan, positions: dict[_Item, int], cancel: Event,
    result: dict[str, Any], before_write: BeforeCleanupWrite | None,
) -> None:
    previous = None
    for done, item in enumerate(plan.targets):
        if before_write and not cancel.is_set():
            try:
                before_write(previous, item.public("pending", "in_flight"))
            except OSError:
                result.update(blocked_reason="checkpoint_failed", receipt_incomplete=True)
                break
        if cancel.is_set():
            break
        if str(client.login_uid) != plan.account_uid:
            result["blocked_reason"] = "account_changed"
            break
        if not done and plan.expired():
            result["blocked_reason"] = "expired"
            break
        previous = _write_one(client, item, plan.account_uid)
        result["items"][positions[item]] = previous


def _summarize(result: dict[str, Any]) -> None:
    for receipt in result["items"]:
        if receipt["status"] == "planned":
            if result["cancelled"]:
                receipt.update(status="cancelled", reason="cancelled")
            elif result["blocked_reason"]:
                receipt.update(status="skipped", reason=result["blocked_reason"])
        delete_post = receipt["action"] == "delete"
        status = receipt["status"]
        if status in {"protected", "skipped"}:
            result["skipped"] += 1
            if receipt["reason"] in {"unowned", "ambiguous_source", "invalid_target"}:
                result["skipped_unowned" if delete_post else "skipped_unowned_follows"] += 1
            elif status == "protected" and delete_post:
                result["skipped_whitelist"] += 1
        elif status == "confirmed" or (status == "planned" and result["dry_run"]):
            result["deleted" if delete_post else "unfollowed"] += 1
        elif status in {"unknown", "failed"}:
            result["failed"] += 1
            if status == "unknown":
                result["outcome_unknown"] = True
        if receipt.get("receipt_incomplete"):
            result["receipt_incomplete"] = True


def clear_follows(
    client: BilibiliClient,
    *,
    max_days: int = DEFAULT_MAX_DAYS,
    delete_dynamic: bool = True,
    unfollow: bool = True,
    white_list: str = "",
    partition_name: str | None = None,
    expected_partition: str | None = None,
    dry_run: bool = True,
    on_plan: Callable[[CleanupPlan], None] | None = None,
    plan: CleanupPlan | None = None,
    cancel_event: Event | None = None,
    before_write: BeforeCleanupWrite | None = None,
) -> dict[str, Any]:
    """完整预演通过 on_plan 交付计划。执行要求显式 False 和服务端取出的原计划。"""
    try:
        max_days = max(1, int(max_days))
    except (TypeError, ValueError):
        max_days = DEFAULT_MAX_DAYS
    account_uid = str(client.login_uid or "")
    if not _positive_int(client.login_uid):
        raise RuntimeError("无法确认清理账号")
    if type(delete_dynamic) is not bool or type(unfollow) is not bool or not (unfollow or delete_dynamic):
        raise ValueError("请明确选择删除转发或取关，至少选择一项")
    name = _resolve_partition_name(None, int(account_uid))
    dry_run = dry_run is not False
    cancel = cancel_event or Event()
    parts = [part.strip() for part in white_list.replace("，", ",").split(",") if part.strip()]
    if any(not _positive_int(part) for part in parts):
        raise ValueError("白名单只能填写正整数 UID，并用逗号分隔")
    white = frozenset(str(int(part)) for part in parts)
    result: dict[str, Any] = {
        "scanned": 0, "deleted": 0, "unfollowed": 0, "skipped": 0,
        "skipped_unowned": 0, "skipped_unowned_follows": 0, "skipped_whitelist": 0,
        "partial": False, "failed": 0, "outcome_unknown": False,
        "partition_name": name, "max_days": max_days, "delete_dynamic": delete_dynamic, "unfollow": unfollow,
        "dry_run": dry_run,
        "account_uid": account_uid, "partition_tagid": "", "expires_at": 0,
        "items": [], "added": [], "removed": [], "blocked_reason": "",
        "cancelled": cancel.is_set(), "receipt_incomplete": False,
    }
    if cancel.is_set():
        return dict(result, blocked_reason="cancelled")
    if (expected_partition is not None and expected_partition != name) or (
        partition_name and partition_name.strip() and partition_name.strip() != name
    ):
        return dict(result, blocked_reason="partition_changed")
    if not dry_run:
        if not isinstance(plan, CleanupPlan):
            return dict(result, blocked_reason="preview_required")
        if plan.account_uid != account_uid:
            return dict(result, blocked_reason="account_changed")
        if plan.expired():
            return dict(result, blocked_reason="expired")
        if plan.partition_name != name:
            return dict(result, blocked_reason="partition_changed")
        if (plan.max_days != max_days or plan.delete_dynamic is not delete_dynamic
                or plan.unfollow is not unfollow or plan.white_uids != white):
            return dict(result, blocked_reason="options_changed")
        result["expires_at"] = plan.expires_at

    posts: dict[str, _Repost] = {}
    feed_complete = True
    reading = "feed"
    try:
        if delete_dynamic:
            posts, result["scanned"], result["skipped"], feed_complete = _scan_reposts(client, cancel)
        if cancel.is_set():
            return dict(result, blocked_reason="cancelled", cancelled=True)
        reading = "members"
        tagid, members, members_complete = _scan_members(client, name, cancel) if unfollow else ("", {}, True)
        reading = "ownership"
        ownership = _ownership(account_uid)
    except (RuntimeError, OSError, httpx.HTTPError, SQLAlchemyError):
        return dict(result, blocked_reason="incomplete_scan", incomplete_source=reading,
                    partial=True, cancelled=cancel.is_set())
    result["partition_tagid"] = tagid
    result["partial"] = not (feed_complete and members_complete)
    items = _classify(posts, members, tagid, ownership, white, max_days, feed_complete)
    positions = {item: index for index, item in enumerate(items) if item.status == "planned"}
    approved = None
    if cancel.is_set():
        result["blocked_reason"] = "cancelled"
    elif result["partial"]:
        result["blocked_reason"] = "incomplete_scan"
        result["incomplete_source"] = "members" if feed_complete else "feed" if members_complete else "both"
    elif str(client.login_uid) != account_uid:
        return dict(result, blocked_reason="account_changed")
    elif _resolve_partition_name(None, int(account_uid)) != name:
        result["blocked_reason"] = "partition_changed"
    elif dry_run:
        result["expires_at"] = int(time.time()) + PLAN_TTL_SECONDS
    else:
        assert plan is not None
        before = set(plan.targets)
        after = positions.keys()
        if plan.expired():
            result["blocked_reason"] = "expired"
        elif plan.partition_tagid != tagid or before != after:
            result["blocked_reason"] = "partition_changed" if plan.partition_tagid != tagid else "targets_changed"
            result["added"] = [item.public() for item in after if item not in before]
            result["removed"] = [item.public() for item in plan.targets if item not in after]
        else:
            approved = plan
    result["items"] = [item.public() for item in items]
    if approved is not None:
        _execute_plan(client, approved, positions, cancel, result, before_write)
    result["cancelled"] = cancel.is_set()
    _summarize(result)
    if dry_run and on_plan and not result["blocked_reason"] and not result["cancelled"]:
        on_plan(CleanupPlan(
            account_uid, name, tagid, max_days, delete_dynamic, unfollow, white, tuple(positions),
            result["expires_at"], time.monotonic() + PLAN_TTL_SECONDS,
        ))
    return result
