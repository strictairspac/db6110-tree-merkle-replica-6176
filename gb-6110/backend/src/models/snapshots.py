from sqlalchemy import JSON, BigInteger, Column, ForeignKey, Integer, String, Table
from .base import metadata


# Content-addressed snapshot storage. Records are stored once per canonical
# digest, so snapshots that differ only in row order share a single row.
snapshots = Table(
    "snapshots", metadata,
    Column("digest", String(64), primary_key=True),
    Column("content", JSON, nullable=False),
    Column("entries", Integer, nullable=False),
    Column("created_at", BigInteger, nullable=False),
)

# Live pins from registered materials. Rows are removed once the material
# expires, which makes the snapshot eligible for cleanup.
case_snapshots = Table(
    "case_snapshots", metadata,
    Column("case_id", ForeignKey("cases.id"), primary_key=True),
    Column("side", String(16), primary_key=True),
    Column("digest", String(64), nullable=False, index=True),
)

# Live pins from in-flight batches. Rows are removed when the batch finishes,
# so a queued batch always keeps its snapshots readable.
run_snapshots = Table(
    "run_snapshots", metadata,
    Column("run_id", ForeignKey("runs.id"), primary_key=True),
    Column("digest", String(64), primary_key=True),
)
