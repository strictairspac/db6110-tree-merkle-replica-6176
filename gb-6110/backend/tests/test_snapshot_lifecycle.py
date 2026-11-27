"""Lifecycle tests for the shared snapshot store.

Covers: order-insensitive dedup, material expiry gating new inspections while
queued batches finish, registration during cleanup, resumable cleanup that
never deletes snapshots pinned by materials or in-flight batches, lifecycle
states in run results, and old review sheets staying queryable.
"""
from time import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, insert, select, update

from src.config.resources import engine
from src.main import app
from src.models.cases import cases
from src.models.runs import runs
from src.models.snapshots import case_snapshots, run_snapshots, snapshots
from src.services.execution import JobFailure, fail, service_one
from src.services.snapshots import expire_cases, sweep


def make_payload(trees, reverse_reference=False, reverse_replica=False):
    reference = [
        {"tree": tree, "street": "槐河路", "status": "巡检完成", "revision": 2}
        for tree in trees
    ]
    replica = [{**row} for row in reference]
    replica[0] = {**replica[0], "status": "待修枝", "revision": 1}
    if reverse_reference:
        reference = list(reversed(reference))
    if reverse_replica:
        replica = list(reversed(replica))
    return {
        "epoch": "2026-11-25T08:40+08:00",
        "replica_epoch": "2026-11-25T08:40+08:00",
        "reference": reference,
        "replica": replica,
    }


def work_off():
    while True:
        try:
            if not service_one():
                return
        except JobFailure as exc:
            fail(exc)


def force_expire(case_id):
    with engine.begin() as db:
        db.execute(update(cases).where(cases.c.id == case_id).values(expires_at=int(time()) - 1))


def stored_digests(digests):
    with engine.connect() as db:
        return set(db.execute(select(snapshots.c.digest).where(snapshots.c.digest.in_(digests))).scalars())


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(scope="module")
def operator(client):
    response = client.post("/auth/login", json={"username": "operator", "password": "test-pass"})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


@pytest.fixture(scope="module")
def reviewer(client):
    response = client.post("/auth/login", json={"username": "reviewer", "password": "test-pass"})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def register(client, auth, payload, title="测试资料"):
    response = client.post("/cases", json={"title": title, "description": "", "payload": payload}, headers=auth)
    assert response.status_code == 201, response.text
    return response.json()


def test_seeded_fixtures_use_shared_store(client, operator):
    entries = client.get("/cases", headers=operator).json()
    assert len(entries) >= 2
    for entry in entries:
        assert entry["expires_at"], "fixtures carry a retention deadline"
        assert entry["snapshot_digests"], "fixtures carry snapshot digests"
        assert isinstance(entry["payload"]["reference"], list), "payloads are hydrated on read"
    with engine.connect() as db:
        pins = db.scalar(select(func.count()).select_from(case_snapshots))
        stored = db.scalar(select(func.count()).select_from(snapshots))
    assert pins == 2 * len(entries)
    assert stored == 3, "ST-XH-1124 stores two sides; ST-DC-1124 sides are identical modulo order"


def test_same_records_different_order_share_storage(client, operator):
    with engine.connect() as db:
        before = db.scalar(select(func.count()).select_from(snapshots))
    first = register(client, operator, make_payload([5001, 5002, 5003]), "正序资料")
    with engine.connect() as db:
        after_first = db.scalar(select(func.count()).select_from(snapshots))
    assert after_first == before + 2, "reference and replica content differ, so two rows"
    second = register(
        client, operator,
        make_payload([5001, 5002, 5003], reverse_reference=True, reverse_replica=True),
        "逆序资料",
    )
    assert second["snapshot_digests"] == first["snapshot_digests"]
    with engine.connect() as db:
        after_second = db.scalar(select(func.count()).select_from(snapshots))
    assert after_second == after_first, "same records in another order share the stored snapshot"


def test_identical_sides_share_one_row(client, operator):
    rows = [{"tree": 5801, "street": "栖霞巷", "status": "待扶正", "revision": 3}]
    payload = {
        "epoch": "2026-11-25T09:00+08:00", "replica_epoch": "2026-11-25T09:00+08:00",
        "reference": rows, "replica": list(reversed(rows)),
    }
    with engine.connect() as db:
        before = db.scalar(select(func.count()).select_from(snapshots))
    entry = register(client, operator, payload, "双侧同内容")
    assert entry["snapshot_digests"]["reference"] == entry["snapshot_digests"]["replica"]
    with engine.connect() as db:
        assert db.scalar(select(func.count()).select_from(snapshots)) == before + 1
        case_id = entry["id"]
        assert db.scalar(
            select(func.count()).select_from(case_snapshots).where(case_snapshots.c.case_id == case_id)
        ) == 2, "both sides pin the shared digest"


def test_expiry_input_validation(client, operator):
    payload = make_payload([5101])
    past = {**payload}
    response = client.post("/cases", json={
        "title": "过去到期", "description": "", "payload": past, "expires_at": "2020-01-01T00:00:00+08:00",
    }, headers=operator)
    assert response.status_code == 422
    response = client.post("/cases", json={
        "title": "未来到期", "description": "", "payload": payload, "expires_at": "2099-01-01T00:00:00+08:00",
    }, headers=operator)
    assert response.status_code == 201, response.text
    assert response.json()["expires_at"] is not None


def test_expired_material_rejects_new_runs(client, operator):
    entry = register(client, operator, make_payload([5201, 5202]), "到期拒收资料")
    force_expire(entry["id"])
    response = client.post(f"/cases/{entry['id']}/runs", json={"parameter": 16}, headers=operator)
    assert response.status_code == 409
    assert "已到期" in response.json()["detail"]


def test_queued_batch_finishes_and_snapshots_survive(client, operator):
    entry = register(client, operator, make_payload([5301, 5302]), "在途保护资料")
    digests = set(entry["snapshot_digests"].values())
    run = client.post(f"/cases/{entry['id']}/runs", json={"parameter": 16}, headers=operator)
    assert run.status_code == 202, run.text
    run_id = run.json()["id"]
    assert {item["state"] for item in run.json()["snapshots"]} == {"occupied"}

    force_expire(entry["id"])
    sweep()
    assert stored_digests(digests) == digests, "in-flight batch pins must survive cleanup"

    work_off()
    finished = client.get(f"/runs/{run_id}", headers=operator).json()
    assert finished["status"] == "done"
    assert finished["result"]["rows"], "queued batch ran to completion after expiry"
    assert {item["state"] for item in finished["snapshots"]} == {"pending_cleanup"}
    assert {item["label"] for item in finished["snapshots"]} == {"待清理"}

    sweep()
    assert stored_digests(digests) == set(), "unreferenced snapshots free their storage"
    released = client.get(f"/runs/{run_id}", headers=operator).json()
    assert {item["state"] for item in released["snapshots"]} == {"released"}
    assert {item["label"] for item in released["snapshots"]} == {"已释放"}
    assert released["result"]["rows"], "old run results stay readable after release"


def test_registration_during_cleanup_and_after_release(client, operator):
    payload = make_payload([5401, 5402])
    first = register(client, operator, payload, "首登资料")
    digests = set(first["snapshot_digests"].values())
    force_expire(first["id"])
    with engine.begin() as db:
        expire_cases(db)
    assert stored_digests(digests) == digests, "pending cleanup: stored but unreferenced"

    # Registration during the cleanup window re-pins the shared snapshots.
    second = register(client, operator, payload, "清理期间复登")
    assert second["snapshot_digests"] == first["snapshot_digests"]
    run = client.post(f"/cases/{second['id']}/runs", json={"parameter": 16}, headers=operator)
    assert run.status_code == 202, "登记成功就能点验"
    work_off()
    assert client.get(f"/runs/{run.json()['id']}", headers=operator).json()["status"] == "done"

    # After full release the same content registers and stores again.
    force_expire(second["id"])
    sweep()
    assert stored_digests(digests) == set()
    third = register(client, operator, payload, "释放后再登")
    assert third["snapshot_digests"] == first["snapshot_digests"]
    assert stored_digests(digests) == digests
    run = client.post(f"/cases/{third['id']}/runs", json={"parameter": 16}, headers=operator)
    assert run.status_code == 202
    work_off()


def test_sweep_is_incremental_and_resumable(client, operator):
    one = register(client, operator, make_payload([5501]), "分批清理甲")
    two = register(client, operator, make_payload([5502]), "分批清理乙")
    digests = set(one["snapshot_digests"].values()) | set(two["snapshot_digests"].values())
    live = client.get("/cases", headers=operator).json()
    now = int(time())
    live_digests = {
        digest
        for entry in live
        if entry["id"] not in {one["id"], two["id"]} and entry["snapshot_digests"]
        and (entry["expires_at"] is None or entry["expires_at"] > now)
        for digest in entry["snapshot_digests"].values()
    }
    assert live_digests
    force_expire(one["id"])
    force_expire(two["id"])

    first_pass = sweep(batch_size=1)
    assert first_pass["released_snapshots"] == 1, "an interrupted sweep releases what it finished"
    assert first_pass["pending_snapshots"] >= 1
    remaining = stored_digests(digests)
    assert 0 < len(remaining) < len(digests)

    second_pass = sweep(batch_size=1)
    assert second_pass["released_snapshots"] == 1, "recovery resumes where the last pass stopped"
    final = sweep()
    assert final["released_snapshots"] >= 2
    assert stored_digests(digests) == set()
    assert final["pending_snapshots"] == 0
    assert stored_digests(live_digests) == live_digests, "snapshots of live materials are never deleted"


def test_reviews_stay_queryable_after_release(client, operator, reviewer):
    entry = register(client, operator, make_payload([5601, 5602]), "核查单留存资料")
    run = client.post(f"/cases/{entry['id']}/runs", json={"parameter": 16}, headers=operator)
    run_id = run.json()["id"]
    work_off()
    signed = client.post(f"/runs/{run_id}/review", json={"note": "复核无误，同意归档。"}, headers=reviewer)
    assert signed.status_code == 201, signed.text

    force_expire(entry["id"])
    sweep()
    assert stored_digests(set(entry["snapshot_digests"].values())) == set()

    review = client.get(f"/runs/{run_id}/review", headers=reviewer)
    assert review.status_code == 200
    assert review.json()["note"] == "复核无误，同意归档。", "旧核查单照常查"
    exported = client.get(f"/runs/{run_id}/export", headers=reviewer)
    assert exported.status_code == 200
    assert {item["state"] for item in exported.json()["snapshots"]} == {"released"}
    detail = client.get(f"/cases/{entry['id']}", headers=operator).json()
    assert detail["payload"]["reference"]["released"] is True


def test_sweep_endpoint_requires_operator(client, operator, reviewer):
    response = client.post("/maintenance/sweep", headers=reviewer)
    assert response.status_code == 403
    response = client.post("/maintenance/sweep", headers=operator)
    assert response.status_code == 200
    assert set(response.json()) == {"expired_cases", "released_snapshots", "pending_snapshots"}


def test_migration_backfills_legacy_rows(client, operator):
    from migrations import v002_snapshot_store

    legacy_payload = make_payload([5701, 5702])
    with engine.begin() as db:
        case_id = db.execute(insert(cases).values(
            code="CASE-LEGACY01", title="存量资料", description="", payload=legacy_payload,
            expires_at=None, snapshot_digests=None, created_by="legacy",
        )).inserted_primary_key[0]
        run_id = db.execute(insert(runs).values(
            case_id=case_id, status="queued", parameter=16, actor="legacy",
            created_at=int(time()), snapshot_digests=None,
        )).inserted_primary_key[0]
        v002_snapshot_store.upgrade(db)
        row = db.execute(select(cases).where(cases.c.id == case_id)).mappings().first()
        assert row["snapshot_digests"], "backfill records digests"
        assert row["payload"]["reference"]["$snapshot"], "backfill stores shallow payloads"
        pins = db.scalar(select(func.count()).select_from(case_snapshots).where(case_snapshots.c.case_id == case_id))
        assert pins == 2
        run = db.execute(select(runs).where(runs.c.id == run_id)).mappings().first()
        assert run["snapshot_digests"] == row["snapshot_digests"]
        assert db.scalar(select(func.count()).select_from(run_snapshots).where(run_snapshots.c.run_id == run_id)) == 2
        v002_snapshot_store.upgrade(db)  # Idempotent: running the migration again is a no-op.

    work_off()
    finished = client.get(f"/runs/{run_id}", headers=operator).json()
    assert finished["status"] == "done", "backfilled queued batch executes from the shared store"
    assert {item["state"] for item in finished["snapshots"]} == {"occupied"}, "legacy material has no expiry"
