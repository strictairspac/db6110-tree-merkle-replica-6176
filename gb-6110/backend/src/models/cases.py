from sqlalchemy import JSON, BigInteger, Column, Integer, String, Table
from .base import metadata


cases = Table(
    "cases", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("code", String(48), unique=True, nullable=False),
    Column("title", String(120), nullable=False),
    Column("description", String(420), nullable=False),
    Column("payload", JSON, nullable=False),
    Column("expires_at", BigInteger, nullable=True),
    Column("snapshot_digests", JSON(none_as_null=True), nullable=True),
    Column("created_by", String(48), nullable=False),
)
