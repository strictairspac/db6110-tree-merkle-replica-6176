from datetime import datetime
from time import time

from pydantic import BaseModel, Field, field_validator

from src.utils.serial import canonical_json


class CaseInput(BaseModel):
    title: str = Field(min_length=2, max_length=120)
    description: str = Field(default="", max_length=420)
    payload: dict
    expires_at: datetime | None = None

    @field_validator("title")
    @classmethod
    def check_title(cls, title):
        if len(title.strip()) < 2:
            raise ValueError("请输入至少两个字符的名称")
        return title.strip()

    @field_validator("payload")
    @classmethod
    def check_size(cls, payload):
        if len(canonical_json(payload)) > 750_000:
            raise ValueError("样本数据不能超过 750 KB")
        return payload

    @field_validator("expires_at")
    @classmethod
    def check_expiry(cls, expires_at):
        if expires_at is None or isinstance(expires_at, int):
            return expires_at
        if expires_at.tzinfo is None:
            raise ValueError("到期时间须带时区")
        if expires_at.timestamp() <= time():
            raise ValueError("到期时间须晚于当前时间")
        return expires_at


class CaseEntry(CaseInput):
    id: int
    code: str
    created_by: str
    expires_at: int | None = None
    snapshot_digests: dict | None = None
