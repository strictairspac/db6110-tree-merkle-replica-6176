from time import time
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import insert, select

from src.config.settings import CASE_TTL_HOURS
from src.domain import scenario
from src.domain.scenario import MARKER
from src.domain.snapshot import canonical_form
from src.models.cases import cases
from . import snapshots as store
from .audit import record


def resolve_expiry(expires_at):
    """Epoch seconds for the retention deadline; None means the material does not expire."""
    if expires_at is not None:
        return int(expires_at.timestamp())
    if CASE_TTL_HOURS > 0:
        return int(time()) + CASE_TTL_HOURS * 3600
    return None


def register(db, *, title, description, payload, expires_at, created_by, code=None):
    reference, replica = scenario.normalize(payload)
    ref_digest, ref_rows = canonical_form(reference)
    rep_digest, rep_rows = canonical_form(replica)
    # Lock snapshot rows in digest order so concurrent registrations cannot deadlock.
    for digest, rows in sorted(((ref_digest, ref_rows), (rep_digest, rep_rows)), key=lambda side: side[0]):
        store.ensure(db, digest, rows)
    digests = {"reference": ref_digest, "replica": rep_digest}
    shallow = {**payload, "reference": {MARKER: digests["reference"]}, "replica": {MARKER: digests["replica"]}}
    change = db.execute(insert(cases).values(
        code=code or f"CASE-{uuid4().hex[:12].upper()}", title=title, description=description,
        payload=shallow, expires_at=expires_at, snapshot_digests=digests, created_by=created_by,
    ))
    case_id = change.inserted_primary_key[0]
    store.pin_case(db, case_id, digests)
    return case_id


def create(db, data, actor):
    try:
        case_id = register(
            db, title=data.title, description=data.description, payload=data.payload,
            expires_at=resolve_expiry(data.expires_at), created_by=actor,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    record(db, "create_case", actor, "case", case_id)
    return get(db, case_id)


def get_row(db, case_id):
    entry = db.execute(select(cases).where(cases.c.id == case_id)).mappings().first()
    if entry is None:
        raise HTTPException(404, "资料不存在")
    return dict(entry)


def get(db, case_id):
    entry = get_row(db, case_id)
    entry["payload"] = store.hydrate(db, entry["payload"])
    return entry


def list_entries(db):
    entries = [
        dict(row) for row in db.execute(select(cases).order_by(cases.c.id.desc()).limit(100)).mappings()
    ]
    for entry, payload in zip(entries, store.hydrate_many(db, [entry["payload"] for entry in entries])):
        entry["payload"] = payload
    return entries
