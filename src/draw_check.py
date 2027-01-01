"""中奖深检（源自 LAS lib/check.js isMe）。

对 @我 / 回复 / 私信三类未读消息做关键词判定（`~` 前缀=黑名单、普通=白名单、
优先级递增，命中即判为"可能中奖"）。仅在完整扫描且通知确认送达后标记命中私信已读。

关键词默认值与覆盖：`config/notify.json` 顶层 `"keywords": [...]`。
- 未提供 / null：使用 DEFAULT_KEYWORDS；
- 显式 []：禁用关键词命中，不再偷偷回退默认规则。
"""
from __future__ import annotations

import re
from typing import Any

import httpx

from src.bilibili_client import BilibiliClient
from src.message_api import (
    fetch_dm_messages,
    list_dm_sessions,
    list_feed,
    mark_dm_read,
)
from src.message_types import DmSession, MessageEntry, MessageType
from src.notify import load_notify_config, send_notify, validate_notify_channels

DEFAULT_KEYWORDS = [
    "中奖|恭喜|获得|幸运|抽中|奖品|填写地址|核对信息",
    "~预约成功|预约主题|预约已成功",
]

_DM_LIMIT = 20
_READ_ERRORS = (RuntimeError, httpx.HTTPError, ValueError, TypeError, AttributeError, OverflowError)


def notify_keywords(config: dict) -> list[str]:
    patterns = config.get("keywords")
    if patterns is None:
        return DEFAULT_KEYWORDS
    if not isinstance(patterns, list) or not all(isinstance(p, str) for p in patterns):
        raise ValueError("中奖关键词应为字符串列表")
    return patterns


def validate_notify_settings(config: dict) -> None:
    notify_keywords(config)
    validate_notify_channels(config)


def judge_keywords(text: str, patterns: list[str] | None = None) -> bool:
    """关键词判定（LAS judge 语义）：`~` 开头为黑名单（命中置 False），
    其余为白名单（命中置 True）；后面的规则优先级更高。

    `patterns is None` 才使用默认规则；显式空列表表示禁用匹配。
    """
    text = str(text or "")
    if not text:
        return False
    result = False
    effective_patterns = DEFAULT_KEYWORDS if patterns is None else patterns
    for raw in effective_patterns:
        raw = str(raw).strip()
        if not raw:
            continue
        is_black = raw.startswith("~")
        pattern = raw[1:] if is_black else raw
        try:
            matched = re.search(pattern, text) is not None
        except re.error:
            matched = pattern in text
        if matched:
            result = not is_black
    return result


def _entry_lines(entries: list[MessageEntry]) -> list[str]:
    lines: list[str] = []
    for entry in entries:
        line = f"- {entry.talker_name or entry.talker_id}: {entry.text or entry.title}"
        if entry.title and entry.text:
            line = f"- {entry.talker_name or entry.talker_id} [{entry.title}]: {entry.text}"
        if getattr(entry, "raw", None) and isinstance(entry.raw, dict):
            uri = str(entry.raw.get("uri") or "")
            if uri:
                line = f"{line} [{uri}]"
        lines.append(line)
    return lines


def _build_desp(results: dict[str, Any]) -> str:
    parts: list[str] = []
    at = results.get("at") or []
    reply = results.get("reply") or []
    dm = results.get("dm") or []
    if at:
        parts.append("## [@我的]\n" + "\n".join(_entry_lines(at)))
    if reply:
        parts.append("## [回复我的]\n" + "\n".join(_entry_lines(reply)))
    for item in dm:
        talker = str(item.get("talker_name") or item.get("talker_id") or "未知")
        parts.append(f"## [私信·{talker}]\n" + "\n".join(_entry_lines(item.get("entries") or [])))
    return "\n\n".join(parts)


def _account_label(account_uid: int | None) -> str:
    """通知里的账号标识。多账号轮转下不写清是哪个号，收到提醒也不知道去哪领奖。

    昵称取自账号资料缓存；取不到就只写 UID——标识不完整也好过没有标识。
    """
    if not account_uid:
        return ""
    name = ""
    try:
        from src.db.models import AccountProfileCacheRow
        from src.db.session import session_scope

        with session_scope() as session:
            row = session.get(AccountProfileCacheRow, int(account_uid))
            name = str(row.uname or "") if row is not None else ""
    except Exception:
        name = ""
    return f"{name}（UID {account_uid}）" if name else f"UID {account_uid}"


def _ack_seqno(session: DmSession, messages: list[MessageEntry]) -> int:
    """仅确认完整覆盖会话快照的连续来信，防止未读窗口被新消息或自己发出的消息挤占。"""
    if len(messages) != session.unread_count or not messages or session.talker_id <= 0:
        return 0
    last_msg = session.raw.get("last_msg") or {}
    end = session.raw.get("last_msg_seqno") or last_msg.get("msg_seqno")
    if type(end) not in (int, str) or not str(end).isdecimal() or int(end) < len(messages):
        return 0
    end = int(end)
    expected = {str(i) for i in range(end - len(messages) + 1, end + 1)}
    seqs = {str(m.raw.get("msg_seqno")) for m in messages}
    return end if seqs == expected else 0


def check_prize_draw(
    client: BilibiliClient,
    *,
    keywords: list[str] | None = None,
    max_reply_entries: int = 20,
    max_dm_sessions: int = 20,
    push: bool = True,
    account_uid: int | None = None,
    config: dict | None = None,
) -> dict[str, Any]:
    """执行中奖深检。

    返回 {at, reply, dm, total, pushed, delivered, acknowledged, send_result}：
    - at/reply：命中的通知条目列表
    - dm：命中的私信会话 [{talker_id, talker_name, entries}]
    - delivered：是否至少一个通知渠道确认送达（不再"调用了 send_notify 就算成功"）
    - acknowledged：私信是否已被标记已读（仅在确认送达后才标记，避免吞掉中奖提醒）
    """
    if config is None:
        config = load_notify_config(account_uid)
    patterns = notify_keywords(config) if keywords is None else keywords
    failed: list[str] = []
    results: dict[str, Any] = {"at": [], "reply": [], "dm": [], "failed_sources": failed}
    for kind in (MessageType.AT, MessageType.REPLY):
        try:
            entries, _ = list_feed(client, kind)
            results[kind.value] = [
                entry for entry in entries[:max_reply_entries] if judge_keywords(entry.text or entry.title, patterns)
            ]
        except _READ_ERRORS:
            failed.append(kind.value)

    pending: list[tuple[int, int]] = []
    incomplete = unread = failed_reads = 0
    try:
        sessions = list_dm_sessions(client, size=max_dm_sessions)
    except _READ_ERRORS:
        failed.append("dm")
        sessions = []
    for session in sessions:
        if session.unread_count <= 0:
            continue
        unread += 1
        try:
            messages = fetch_dm_messages(
                client, session.talker_id, session_type=1, size=min(session.unread_count, _DM_LIMIT),
            )
            incoming = [m for m in messages if str(m.raw.get("sender_uid")) == str(session.talker_id)]
            seqno = _ack_seqno(session, incoming)
        except _READ_ERRORS:
            failed_reads += 1
            incomplete += 1
            continue
        if not seqno:
            incomplete += 1
        hits = [m for m in incoming if judge_keywords(m.text or m.title, patterns)]
        if hits:
            results["dm"].append({
                "talker_id": session.talker_id, "talker_name": session.talker_name, "entries": hits,
            })
            if seqno:
                pending.append((session.talker_id, seqno))
    if unread and failed_reads == unread:
        failed.append("dm")

    total = len(results["at"]) + len(results["reply"]) + sum(len(item["entries"]) for item in results["dm"])
    send_result: dict[str, Any] = {"sent": [], "skipped": []}
    if push and total:
        desp = _build_desp(results)
        label = _account_label(account_uid)
        title = f"Binggo：{label} 可能中奖了" if label else "Binggo：账号可能中奖了"
        if label:
            desp = f"账号：{label}\n\n{desp}"
        send_result = send_notify(title, desp, config=config)

    delivered = bool(send_result.get("sent"))
    ack_failed = 0
    if delivered:
        for talker_id, seqno in pending:
            if not mark_dm_read(client, talker_id, seqno=seqno):
                ack_failed += 1
    results.update(
        total=total, pushed=delivered, delivered=delivered, send_result=send_result,
        partial=bool(failed or incomplete), dm_incomplete=incomplete,
        delivery_unconfirmed=bool(push and total and not delivered),
        ack_required=bool(pending), ack_failed=ack_failed,
        acknowledged=delivered and bool(pending) and not ack_failed and len(pending) == len(results["dm"]),
    )
    return results
