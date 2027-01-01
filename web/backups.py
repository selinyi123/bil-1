"""控制台仅接受本机快照编号，无上传、下载或原地覆盖入口。"""
from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from src.db.backups import BackupError, BackupInfo, create_backup, list_backups
from src.db.recovery import Rehearsal, rehearse_backup
from src.db.schema import SCHEMA_VERSION
from web.api_errors import AppError, ErrorCode

router = APIRouter(prefix="/api/backups", tags=["stable"])


class CreateBackupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RehearsalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    backup_id: str = Field(min_length=1, max_length=140, strict=True)


@router.get("")
def api_list_backups() -> list[BackupInfo]:
    try:
        return list_backups()
    except BackupError as exc:
        raise AppError(ErrorCode.INTERNAL, str(exc)) from None


@router.post("")
def api_create_backup(_request: CreateBackupRequest | None = None) -> BackupInfo:
    try:
        return create_backup(kind="manual", expected_version=SCHEMA_VERSION)
    except BackupError as exc:
        raise AppError(ErrorCode.INTERNAL, str(exc)) from None


@router.post("/rehearse")
def api_rehearse_backup(request: RehearsalRequest) -> Rehearsal:
    try:
        return rehearse_backup(request.backup_id)
    except BackupError as exc:
        raise AppError(ErrorCode.VALIDATION_ERROR, str(exc)) from None
