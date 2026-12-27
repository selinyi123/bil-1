from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from src.db.json_cols import dumps_json, loads_json
from src.db.models import ActivityRow

_PROMOTED_KEYS = (
    "dynamic_id",
    "source_url",
    "lottery_type",
    "business_id",
    "business_type",
    "draw_status",
    "lottery_time",
    "activity_status",
    "draw_tag",
    "status_classified",
    "skipped",
    "platform_participated",
    "reserve_reserved",
    "repost_count",
    "enriched_at",
    "status_code",
    "skip_reason",
    "lottery_detail_url",
    "user_status_source",
)


_FALSE_STRINGS = frozenset({"", "0", "false", "no", "off", "none", "null"})


def _as_bool(value: Any) -> bool | None:
    """宽松转 bool；字符串按字面量判定，避免 bool("false") 被翻成 True。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in _FALSE_STRINGS
    return bool(value)


def _as_bool_strict(value: Any, *, default: bool = False) -> bool:
    """非空 bool 列用：沿用 _as_bool 的字符串判定，None 回落 default。"""
    coerced = _as_bool(value)
    return default if coerced is None else coerced


def activity_dict_to_row(item: dict[str, Any], *, updated_at: int | None = None) -> ActivityRow:
    dynamic_id = str(item.get("dynamic_id") or "").strip()
    if not dynamic_id:
        raise ValueError("activity missing dynamic_id")
    lottery_time = item.get("lottery_time")
    try:
        lottery_time_i = int(lottery_time) if lottery_time is not None else None
    except (TypeError, ValueError):
        lottery_time_i = None
    enriched_at = item.get("enriched_at")
    try:
        enriched_at_i = int(enriched_at) if enriched_at is not None else None
    except (TypeError, ValueError):
        enriched_at_i = None
    status_code = item.get("status_code")
    try:
        status_code_i = int(status_code) if status_code is not None else None
    except (TypeError, ValueError):
        status_code_i = None
    repost_count = item.get("repost_count")
    try:
        repost_count_i = int(repost_count) if repost_count is not None else None
    except (TypeError, ValueError):
        repost_count_i = None

    return ActivityRow(
        dynamic_id=dynamic_id,
        source_url=str(item["source_url"]) if item.get("source_url") is not None else None,
        lottery_type=str(item["lottery_type"]) if item.get("lottery_type") is not None else None,
        business_id=str(item["business_id"]) if item.get("business_id") is not None else None,
        business_type=str(item["business_type"]) if item.get("business_type") is not None else None,
        draw_status=str(item["draw_status"]) if item.get("draw_status") is not None else None,
        lottery_time=lottery_time_i,
        activity_status=str(item["activity_status"]) if item.get("activity_status") is not None else None,
        draw_tag=str(item["draw_tag"]) if item.get("draw_tag") is not None else None,
        status_classified=_as_bool_strict(item.get("status_classified")),
        skipped=_as_bool_strict(item.get("skipped")),
        platform_participated=_as_bool(item.get("platform_participated")),
        reserve_reserved=_as_bool(item.get("reserve_reserved")),
        repost_count=repost_count_i,
        enriched_at=enriched_at_i,
        status_code=status_code_i,
        skip_reason=str(item["skip_reason"]) if item.get("skip_reason") is not None else None,
        lottery_detail_url=str(item["lottery_detail_url"])
        if item.get("lottery_detail_url") is not None
        else None,
        user_status_source=str(item["user_status_source"])
        if item.get("user_status_source") is not None
        else None,
        payload_json=dumps_json(item),
        updated_at=int(updated_at if updated_at is not None else time.time()),
    )


def row_to_activity_dict(row: ActivityRow | Mapping[str, Any]) -> dict[str, Any]:
    """单行与流式批量读取共用升格列覆盖规则，保留 JSON 中的嵌套字段。"""
    values = row.model_dump() if isinstance(row, ActivityRow) else row
    item = loads_json(values["payload_json"], default={})
    if not isinstance(item, dict):
        item = {}
    for key in _PROMOTED_KEYS:
        value = values[key]
        if key in ("skipped", "status_classified"):
            value = bool(value)
        elif key == "business_type" and key in item:
            # 升格列为 str，旧 JSON 常为 int，列值变化时尽量保留原类型。
            if value is None or str(item[key]) == str(value):
                continue
            if isinstance(item[key], int):
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    pass
        if value is not None or key not in item:
            item[key] = value
    return item
