import json
from sqlalchemy import func, select

from migrations import v001_workbench, v002_snapshot_store
from src.config.resources import engine
from src.config.settings import DEMO_PASSWORD
from src.constants.roles import Role
from src.domain.scenario import FIXTURES
from src.models.cases import cases
from src.models.users import users
from src.services.cases import register
from src.services.snapshots import insert_ignore
from src.utils.passwords import hash_password


def insert_new(db, table, key, values):
    insert_ignore(db, table, values, key)


def setup_schema():
    with engine.begin() as db:
        v001_workbench.upgrade(db)
        v002_snapshot_store.upgrade(db)


def seed():
    with engine.begin() as db:
        existing = set(db.execute(select(users.c.username)).scalars())
        for role in Role:
            if role.value not in existing:
                insert_new(db, users, "username", {
                    "username": role.value, "role": role.value, "password_hash": hash_password(DEMO_PASSWORD),
                })
        seeded = set(db.execute(select(cases.c.code)).scalars())
        for fixture in FIXTURES:
            if fixture["code"] not in seeded:
                register(
                    db, title=fixture["title"], description=fixture["description"],
                    payload=fixture["payload"], expires_at=fixture.get("expires_at"),
                    created_by="seed", code=fixture["code"],
                )
        return {table.name: db.scalar(select(func.count()).select_from(table)) for table in (users, cases)}


if __name__ == "__main__":
    setup_schema()
    print(json.dumps(seed(), sort_keys=True))
