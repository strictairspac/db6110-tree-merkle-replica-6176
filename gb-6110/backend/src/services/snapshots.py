import logging
from time import time

from sqlalchemy import delete, func, insert, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from src.config.resources import engine
from src.config.settings import CLEANUP_BATCH_SIZE
from src.domain.scenario import MARKER
from src.models.cases import cases
from src.models.snapshots import case_snapshots, run_snapshots, snapshots
from .audit import record

logger = logging.getLogger(__name__)

# Snapshot lifecycle states reported in run results.
OCCUPIED = "occupied"
PENDING = "pending_cleanup"
RELEASED = "released"
LABELS = {OCCUPIED: "仍被占用", PENDING: "待清理", RELEASED: "已释放"}


def insert_ignore(db, table, values, key):
    if db.dialect.name == "postgresql":
        statement = pg_insert(table).values(**values).on_conflict_do_nothing()
    elif db.dialect.name == "sqlite":
        statement = sqlite_insert(table).values(**values).on_conflict_do_nothing()
    else:
        statement = mysql_insert(table).values(**values).on_duplicate_key_update(**{key: table.c[key]})
    db.execute(statement)


def ensure(db, digest, rows):
    """Store the snapshot if absent and hold its row lock for this transaction.

    Registration and cleanup serialize on the snapshot row lock: a snapshot
    that is being registered cannot be deleted underneath the registration.
    """
    values = {"digest": digest, "content": rows, "entries": len(rows), "created_at": int(time())}
    insert_ignore(db, snapshots, values, "digest")
    locked = db.execute(select(snapshots.c.digest).where(snapshots.c.digest == digest).with_for_update()).first()
    if locked is None:
        # Cleanup released the row between our insert and our lock; store it again.
        insert_ignore(db, snapshots, values, "digest")
        db.execute(select(snapshots.c.digest).where(snapshots.c.digest == digest).with_for_update()).first()


def pin_case(db, case_id, digests):
    for side, digest in digests.items():
        db.execute(insert(case_snapshots).values(case_id=case_id, side=side, digest=digest))


def pin_run(db, run_id, digests):
    for digest in sorted(set(digests)):
        insert_ignore(db, run_snapshots, {"run_id": run_id, "digest": digest}, "run_id")


def unpin_run(db, run_id):
    db.execute(delete(run_snapshots).where(run_snapshots.c.run_id == run_id))


def _marker_digests(payload):
    if not isinstance(payload, dict):
        return set()
    return {
        marker[MARKER]
        for side in ("reference", "replica")
        if isinstance((marker := payload.get(side)), dict) and MARKER in marker
    }


def _hydrate_with(payload, stored):
    hydrated = dict(payload)
    for side in ("reference", "replica"):
        marker = payload.get(side)
        if isinstance(marker, dict) and MARKER in marker:
            content = stored.get(marker[MARKER])
            hydrated[side] = content if content is not None else {**marker, "released": True}
    return hydrated


def hydrate(db, payload):
    """Replace snapshot markers with stored rows; mark released snapshots."""
    if not isinstance(payload, dict):
        return payload
    digests = _marker_digests(payload)
    if not digests:
        return payload
    stored = dict(
        db.execute(select(snapshots.c.digest, snapshots.c.content).where(snapshots.c.digest.in_(digests))).all()
    )
    return _hydrate_with(payload, stored)


def hydrate_many(db, payloads):
    """Hydrate many payloads with a single store lookup."""
    digests = set().union(*(_marker_digests(payload) for payload in payloads)) if payloads else set()
    if not digests:
        return list(payloads)
    stored = dict(
        db.execute(select(snapshots.c.digest, snapshots.c.content).where(snapshots.c.digest.in_(digests))).all()
    )
    return [_hydrate_with(payload, stored) if isinstance(payload, dict) else payload for payload in payloads]


def states(db, digests):
    """Current lifecycle state for each digest: occupied, pending cleanup or released."""
    wanted = sorted(set(digests))
    if not wanted:
        return {}
    present = set(db.execute(select(snapshots.c.digest).where(snapshots.c.digest.in_(wanted))).scalars())
    pinned = set(db.execute(
        select(case_snapshots.c.digest).where(case_snapshots.c.digest.in_(wanted)).distinct()
    ).scalars())
    pinned |= set(db.execute(
        select(run_snapshots.c.digest).where(run_snapshots.c.digest.in_(wanted)).distinct()
    ).scalars())
    return {
        digest: RELEASED if digest not in present else OCCUPIED if digest in pinned else PENDING
        for digest in wanted
    }


def expire_cases(db, now=None):
    """Drop snapshot pins of materials whose retention deadline has passed."""
    now = int(time()) if now is None else now
    doomed = db.execute(
        select(case_snapshots.c.case_id).join(cases, cases.c.id == case_snapshots.c.case_id)
        .where(cases.c.expires_at.is_not(None), cases.c.expires_at <= now).distinct()
    ).scalars().all()
    for case_id in doomed:
        db.execute(delete(case_snapshots).where(case_snapshots.c.case_id == case_id))
        record(db, "expire_case", "sweeper", "case", case_id)
    return doomed


def _unreferenced():
    referenced_case = select(case_snapshots).where(case_snapshots.c.digest == snapshots.c.digest).exists()
    referenced_run = select(run_snapshots).where(run_snapshots.c.digest == snapshots.c.digest).exists()
    return ~referenced_case, ~referenced_run


def _releasable(db, limit):
    return db.execute(
        select(snapshots.c.digest).where(*_unreferenced()).order_by(snapshots.c.digest).limit(limit)
    ).scalars().all()


def _release(db, digest):
    locked = db.execute(select(snapshots.c.digest).where(snapshots.c.digest == digest).with_for_update()).scalar()
    if locked is None:
        return False
    used = db.scalar(select(func.count()).select_from(case_snapshots).where(case_snapshots.c.digest == digest))
    used += db.scalar(select(func.count()).select_from(run_snapshots).where(run_snapshots.c.digest == digest))
    if used:
        return False
    db.execute(delete(snapshots).where(snapshots.c.digest == digest))
    return True


def sweep(batch_size=None):
    """Expire due materials and release unreferenced snapshots.

    Every step commits on its own, so an interrupted sweep simply leaves the
    remaining work to the next pass; snapshots still referenced by materials
    or in-flight batches are never deleted.
    """
    batch_size = batch_size or CLEANUP_BATCH_SIZE
    with engine.begin() as db:
        expired = expire_cases(db)
        candidates = _releasable(db, batch_size)
    released = 0
    for digest in candidates:
        with engine.begin() as db:
            released += 1 if _release(db, digest) else 0
    with engine.connect() as db:
        pending = db.scalar(select(func.count()).select_from(snapshots).where(*_unreferenced()))
    outcome = {"expired_cases": len(expired), "released_snapshots": released, "pending_snapshots": pending}
    if expired or released:
        logger.info("Sweep finished: %s", outcome)
    return outcome
