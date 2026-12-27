from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator


class WatchUserRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mid: int = Field(..., gt=0, le=2**63 - 1)

    @field_validator("mid", mode="before")
    @classmethod
    def parse_mid(cls, value: object) -> int:
        if isinstance(value, str):
            text = value.strip()
            if not text.isdigit():
                raise ValueError("MID 无效")
            return int(text)
        if type(value) is int:
            return value
        if isinstance(value, float) and value.is_integer() and value < 2**53:
            return int(value)
        raise ValueError("MID 无效")
