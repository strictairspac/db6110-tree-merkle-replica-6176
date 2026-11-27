from time import time

from fastapi import HTTPException
from sqlalchemy import insert, select

from src.constants.job_state import JobState
from src.domain.scenario import CONFIG
from src.models.cases import cases
from src.models.runs import runs
from . import audit, cases as case_service
from . import snapshots as store


def query():
    return select(runs, cases.c.title.label("case_title")).join(cases, cases.c.id == runs.c.case_id)


def annotate(db, entries):
    """Attach the current lifecycle state of every snapshot a batch references."""
    wanted = {digest for entry in entries for digest in (entry.get("snapshot_digests") or {}).values()}
    states = store.states(db, wanted)
    for entry in entries:
        digests = entry.get("snapshot_digests") or {}
        entry["snapshots"] = [
            {"side": side, "digest": digest, "state": (state := states.get(digest, store.RELEASED)),
             "label": store.LABELS[state]}
            for side, digest in sorted(digests.items())
        ]
    return entries


def get(db, run_id):
    run = db.execute(query().where(runs.c.id == run_id)).mappings().first()
    if run is None:
        raise HTTPException(404, "执行批次不存在")
    return annotate(db, [dict(run)])[0]


def list_entries(db):
    entries = [dict(row) for row in db.execute(query().order_by(runs.c.id.desc()).limit(100)).mappings()]
    return annotate(db, entries)


def enqueue(db, case_id, parameter, actor):
    if parameter > CONFIG["max_parameter"]:
        raise HTTPException(422, f"参数不能超过 {CONFIG['max_parameter']}")
    case = case_service.get_row(db, case_id)
    if case["expires_at"] is not None and case["expires_at"] <= int(time()):
        raise HTTPException(409, "资料已到期，停止接受新点验；已排队的批次会照常跑完")
    digests = case.get("snapshot_digests") or {}
    change = db.execute(insert(runs).values(
        case_id=case_id, status=JobState.QUEUED, parameter=parameter, actor=actor,
        created_at=int(time()), snapshot_digests=digests,
    ))
    run_id = change.inserted_primary_key[0]
    store.pin_run(db, run_id, digests.values())
    audit.record(db, "enqueue", actor, "run", run_id)
    return get(db, run_id)
