from __future__ import annotations

import time
from typing import Literal

from src.db.models import UserSettingsRow
from src.db.session import session_scope
from src.db.uids import settings_uid

DEFAULT_PARTICIPATE_TEXT = "好运连连！"
DEFAULT_PARTICIPATE_FALLBACK_TEXT = "好运连连！"
MAX_PARTICIPATE_TEXT_LEN = 233
ParticipateTextMode = Literal["custom", "random_comment"]
DEFAULT_PARTICIPATE_TEXT_MODE: ParticipateTextMode = "custom"
VALID_PARTICIPATE_TEXT_MODES = frozenset({"custom", "random_comment"})


def _load_raw_for_uid(uid: str | int) -> dict:
    uid = str(uid)
    with session_scope() as session:
        row = session.get(UserSettingsRow, uid)
        if row is None:
            return {}
        return {
            "participate_text": row.participate_text,
            "participate_fallback_text": row.participate_fallback_text,
            "participate_text_mode": row.participate_text_mode,
        }


def _save_raw_for_uid(data: dict, uid: str | int) -> None:
    uid = str(uid)
    now = int(time.time())
    with session_scope() as session:
        row = session.get(UserSettingsRow, uid)
        if row is None:
            row = UserSettingsRow(uid=uid, updated_at=now)
            session.add(row)
        if "participate_text" in data:
            row.participate_text = data.get("participate_text")
        if "participate_fallback_text" in data:
            row.participate_fallback_text = data.get("participate_fallback_text")
        if "participate_text_mode" in data:
            row.participate_text_mode = data.get("participate_text_mode")
        row.updated_at = now


def normalize_participate_text(text: str) -> str:
    cleaned = (text or "").strip()
    if not cleaned:
        return DEFAULT_PARTICIPATE_TEXT
    return cleaned[:MAX_PARTICIPATE_TEXT_LEN]


def get_participate_text() -> str:
    return get_participate_text_for_uid(settings_uid())


def get_participate_text_for_uid(uid: str | int) -> str:
    raw = _load_raw_for_uid(uid).get("participate_text")
    if isinstance(raw, str) and raw.strip():
        return normalize_participate_text(raw)
    return DEFAULT_PARTICIPATE_TEXT


def set_participate_text(text: str) -> str:
    return set_participate_text_for_uid(text, settings_uid())


def set_participate_text_for_uid(text: str, uid: str | int) -> str:
    value = normalize_participate_text(text)
    _save_raw_for_uid({"participate_text": value}, uid)
    return value


def normalize_participate_fallback_text(text: str) -> str:
    cleaned = (text or "").strip()
    if not cleaned:
        return DEFAULT_PARTICIPATE_FALLBACK_TEXT
    return cleaned[:MAX_PARTICIPATE_TEXT_LEN]


def get_participate_fallback_text() -> str:
    return get_participate_fallback_text_for_uid(settings_uid())


def get_participate_fallback_text_for_uid(uid: str | int) -> str:
    raw = _load_raw_for_uid(uid).get("participate_fallback_text")
    if isinstance(raw, str) and raw.strip():
        return normalize_participate_fallback_text(raw)
    return DEFAULT_PARTICIPATE_FALLBACK_TEXT


def set_participate_fallback_text(text: str) -> str:
    return set_participate_fallback_text_for_uid(text, settings_uid())


def set_participate_fallback_text_for_uid(text: str, uid: str | int) -> str:
    value = normalize_participate_fallback_text(text)
    _save_raw_for_uid({"participate_fallback_text": value}, uid)
    return value


def normalize_participate_text_mode(mode: str) -> ParticipateTextMode:
    value = (mode or "").strip().lower()
    if value in VALID_PARTICIPATE_TEXT_MODES:
        return value  # type: ignore[return-value]
    return DEFAULT_PARTICIPATE_TEXT_MODE


def get_participate_text_mode() -> ParticipateTextMode:
    return get_participate_text_mode_for_uid(settings_uid())


def get_participate_text_mode_for_uid(uid: str | int) -> ParticipateTextMode:
    raw = _load_raw_for_uid(uid).get("participate_text_mode")
    if isinstance(raw, str):
        return normalize_participate_text_mode(raw)
    return DEFAULT_PARTICIPATE_TEXT_MODE


def set_participate_text_mode(mode: str) -> ParticipateTextMode:
    return set_participate_text_mode_for_uid(mode, settings_uid())


def set_participate_text_mode_for_uid(mode: str, uid: str | int) -> ParticipateTextMode:
    value = normalize_participate_text_mode(mode)
    _save_raw_for_uid({"participate_text_mode": value}, uid)
    return value


_TEXT_FIELDS = {
    "participate_text": normalize_participate_text,
    "participate_fallback_text": normalize_participate_fallback_text,
    "participate_text_mode": normalize_participate_text_mode,
}


def get_participate_settings_for_uid(uid: str) -> dict[str, str]:
    raw = _load_raw_for_uid(uid)
    return {key: normalize(raw.get(key) or "") for key, normalize in _TEXT_FIELDS.items()}


def update_participate_settings_for_uid(uid: str, changes: dict[str, str]) -> dict[str, str]:
    values = {key: normalize(changes[key]) for key, normalize in _TEXT_FIELDS.items() if key in changes}
    if values:
        _save_raw_for_uid(values, uid)
    return values
