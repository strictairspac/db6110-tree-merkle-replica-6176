import logging

from sqlalchemy import JSON, BigInteger, inspect, select, text, update

from src.models.base import metadata
from src.models.cases import cases
from src.models.runs import runs
from src.models.snapshots import case_snapshots, run_snapshots, snapshots

logger = logging.getLogger(__name__)

NEW_TABLES = [snapshots, case_snapshots, run_snapshots]


def _add_column_if_missing(connection, table, name, column_type):
    existing = {column["name"] for column in inspect(connection).get_columns(table)}
    if name in existing:
        return
    ddl = column_type.compile(dialect=connection.dialect)
    connection.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))


def _backfill_cases(connection):
    """Move inline snapshots of existing materials into the shared store."""
    from src.domain.snapshot import canonical_form, parse_snapshot
    from src.services.snapshots import ensure, pin_case

    rows = connection.execute(select(cases.c.id, cases.c.payload, cases.c.snapshot_digests)).all()
    for row in rows:
        payload = row.payload
        if row.snapshot_digests or not isinstance(payload, dict):
            continue
        reference, replica = payload.get("reference"), payload.get("replica")
        if not isinstance(reference, list) or not isinstance(replica, list):
            continue
        try:
            ref_digest, ref_rows = canonical_form(parse_snapshot(reference, "reference"))
            rep_digest, rep_rows = canonical_form(parse_snapshot(replica, "replica"))
        except ValueError:
            logger.warning("Snapshot backfill skipped case %s: payload does not parse", row.id)
            continue
        for digest, content in sorted(((ref_digest, ref_rows), (rep_digest, rep_rows)), key=lambda side: side[0]):
            ensure(connection, digest, content)
        digests = {"reference": ref_digest, "replica": rep_digest}
        shallow = {
            **payload,
            "reference": {"$snapshot": ref_digest},
            "replica": {"$snapshot": rep_digest},
        }
        connection.execute(
            update(cases).where(cases.c.id == row.id)
            .values(payload=shallow, snapshot_digests=digests)
        )
        pin_case(connection, row.id, digests)


def _backfill_runs(connection):
    """Record snapshot digests on existing batches and pin the queued ones."""
    from src.constants.job_state import JobState
    from src.services.snapshots import pin_run

    entries = connection.execute(
        select(runs.c.id, runs.c.case_id, runs.c.status, runs.c.snapshot_digests)
    ).all()
    for entry in entries:
        if entry.snapshot_digests:
            continue
        digests = connection.scalar(select(cases.c.snapshot_digests).where(cases.c.id == entry.case_id))
        if not digests:
            continue
        connection.execute(update(runs).where(runs.c.id == entry.id).values(snapshot_digests=digests))
        if entry.status == JobState.QUEUED:
            pin_run(connection, entry.id, digests.values())


def upgrade(connection):
    # Version 2 adds the shared snapshot store: additive columns, new tables,
    # and a backfill that moves existing inline snapshots into the store.
    _add_column_if_missing(connection, "cases", "expires_at", BigInteger())
    _add_column_if_missing(connection, "cases", "snapshot_digests", JSON())
    _add_column_if_missing(connection, "runs", "snapshot_digests", JSON())
    metadata.create_all(connection, tables=NEW_TABLES)
    _backfill_cases(connection)
    _backfill_runs(connection)
