"""Rebuild the public SQLite starter solely from the reviewed game catalog.

Run python -m scripts.build_starter from the repository root.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from starlette.requests import Request

from app import db, models
from app.routers import armies, rosters
from app.services import ability_registry

CATALOG = Path(__file__).with_name("starter_catalog.json")
STARTER = CATALOG.parents[1] / "seeds" / "szop.db.seed"
PATROL_POINTS = 1200
# Army ID -> ordered unit IDs and model counts. No saved player loadouts.
DEMO_UNITS = {
    1: {77: 1, 1: 10, 2: 10, 4: 1, 10: 3, 67: 1, 68: 10},
    3: {25: 1, 21: 4, 22: 3, 50: 1, 23: 1},
    4: {72: 1, 31: 12, 26: 3, 27: 3, 29: 1},
    7: {64: 1, 48: 10, 54: 2, 62: 3, 63: 1, 66: 2},
    8: {60: 1, 52: 11, 53: 10, 61: 2, 59: 3},
}


def _load_catalog(session: Session) -> None:
    catalog = json.loads(CATALOG.read_text(encoding="utf-8"))

    def rows(name):
        columns, *values = catalog[name]
        return [dict(zip(columns, row, strict=True)) for row in values]

    session.add(models.RuleSet(id=1, name="Default"))
    ability_registry.sync_definitions(session)
    abilities = {ability_registry.ability_slug(a): a for a in session.scalars(select(models.Ability))}
    for model in (
        models.Armory, models.Army, models.UnitGroup, models.Weapon,
        models.ArmoryDisabledWeapon, models.Unit, models.UnitWeapon,
    ):
        session.execute(model.__table__.insert(), rows(model.__tablename__))

    for row in rows("unit_abilities"):
        params = {"default": bool(row["default"])}
        if row["value"] is not None:
            params["value"] = row["value"]
        session.add(models.UnitAbility(
            unit_id=row["unit_id"], position=row["position"],
            ability=abilities[row["slug"]], params_json=json.dumps(params),
        ))
    session.flush()
    db._initialize_unit_base_sizes(session.connection())

    for row in rows("army_spells"):
        slug = row.pop("slug")
        if slug:
            row.update(kind="ability", ability=abilities[slug])
            details = armies._ability_spell_details(abilities[slug], row["ability_value"])
        else:
            row["kind"] = "weapon"
            details = armies._weapon_spell_details(session.get(models.Weapon, row["weapon_id"]))
        label, description, cost = details
        session.add(models.ArmySpell(**row, base_label=label, description=description, cost=cost))
    session.commit()


def _create_examples(session: Session) -> None:
    # Use the editor's default loadouts and pricing. This actor is never persisted.
    actor = models.User(is_admin=True)
    request = Request({"type": "http", "headers": []})
    for army_id, counts in DEMO_UNITS.items():
        army = session.get(models.Army, army_id)
        roster = models.Roster(name=f"{army.name} — Patrol", army=army, points_limit=PATROL_POINTS)
        session.add(roster)
        session.flush()
        for unit_id, count in counts.items():
            rosters.add_roster_unit(roster.id, request, unit_id, count, session, actor)
        items = rosters._ordered_roster_units(session, roster)
        rosters._apply_roster_order(items, [item.id for item in items])
        session.commit()


def build_starter(destination: Path) -> None:
    engine = create_engine("sqlite://")
    try:
        db.Base.metadata.create_all(engine)
        with Session(engine, autoflush=False, expire_on_commit=False) as session:
            _load_catalog(session)
            _create_examples(session)
            # Keep the artifact independent of the build date and local activity.
            stamp = datetime(2000, 1, 1)
            for table in db.Base.metadata.sorted_tables:
                if "created_at" in table.c and "updated_at" in table.c:
                    session.execute(table.update().values(created_at=stamp, updated_at=stamp))
            session.commit()
        with engine.connect() as conn, TemporaryDirectory(dir=destination.parent) as tmp:
            if conn.exec_driver_sql("PRAGMA foreign_key_check").first():
                raise ValueError("Broken starter references")
            if conn.scalar(select(models.User.id)) is not None:
                raise ValueError("Starter must not contain accounts")
            fresh = Path(tmp) / "starter.sqlite"
            conn.exec_driver_sql("VACUUM INTO ?", (str(fresh),))
            fresh.replace(destination)
    finally:
        engine.dispose()


if __name__ == "__main__":
    build_starter(STARTER)
