import json
import sqlite3
from contextlib import closing

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app import models
from app.data.abilities import find_definition, slug_for_name
from app.services import costs, rules
from scripts.build_starter import PATROL_POINTS, STARTER, build_starter


def test_starter_contains_only_shared_examples(tmp_path):
    rebuilt = tmp_path / "demo.sqlite"
    build_starter(rebuilt)
    with (
        closing(sqlite3.connect(f"{STARTER.as_uri()}?mode=ro", uri=True)) as shipped,
        closing(sqlite3.connect(rebuilt)) as generated,
    ):
        for db in (shipped, generated):
            assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
            assert db.execute("PRAGMA freelist_count").fetchone() == (0,)
            for table in (
                "users", "public_sessions", "public_registration_state",
                "collection_models", "collection_model_slots",
            ):
                assert not db.execute(f"SELECT 1 FROM {table}").fetchone()
            for table in ("units", "abilities", "armies", "armories", "weapons", "rosters"):
                assert not db.execute(f"SELECT 1 FROM {table} WHERE owner_id IS NOT NULL").fetchone()
            assert not db.execute("SELECT 1 FROM weapons WHERE notes IS NOT NULL").fetchone()
            assert not db.execute("SELECT 1 FROM units WHERE passive_custom_names_json IS NOT NULL").fetchone()
            for params, in db.execute("SELECT params_json FROM unit_abilities"):
                assert json.loads(params).keys() <= {"value", "default"}
        for table in (
            "armies", "armories", "weapons", "units", "unit_groups", "rosters",
            "unit_weapons", "armory_disabled_weapons", "rulesets",
        ):
            query = f"SELECT * FROM {table} ORDER BY id"
            assert shipped.execute(query).fetchall() == generated.execute(query).fetchall()


def test_starter_names_and_loadouts():
    with closing(sqlite3.connect(f"{STARTER.as_uri()}?mode=ro", uri=True)) as db:
        assert {name for name, in db.execute("SELECT name FROM armies")} == {
            "Regular Soldiers", "Super Soldiers", "Tribal Raiders", "Mining Clans", "Ancient Machines",
        }
        assert db.execute("SELECT count(*) FROM units").fetchone() == (51,)
        assert db.execute("SELECT count(*) FROM weapons").fetchone() == (252,)
        assert db.execute("SELECT count(*) FROM army_spells").fetchone() == (12,)
        assert db.execute("SELECT count(DISTINCT army_id) FROM rosters").fetchone() == (5,)
        for table in ("armies", "armories", "units", "weapons", "abilities", "rosters"):
            names = " ".join(name for name, in db.execute(f"SELECT name FROM {table}") if name).lower()
            for old in ("space marine", "astartes", "gwardia", "w40k", "votann", "necron",
                        "bolter", "melta", "ogryn", "leman russ", "waagh", "lasgun", "squig"):
                assert old not in names
        items = db.execute("""
            SELECT ru.unit_id, ru.extra_weapons_json, ru.cached_cost, ru.custom_name, ru.composed_models_json
            FROM roster_units ru JOIN rosters r ON r.id=ru.roster_id
            JOIN units u ON u.id=ru.unit_id AND u.army_id=r.army_id
        """).fetchall()
        assert len(items) == 28
        for unit_id, loadout, cost, custom, collection in items:
            assert cost > 0 and custom is None and collection is None
            options = db.execute("SELECT weapon_id FROM unit_weapons WHERE unit_id=?", (unit_id,))
            assert set(json.loads(loadout)["weapons"]) == {str(w) for w, in options}


def test_retired_name_is_still_understood_in_old_imports():
    assert slug_for_name("Waagh!") == slug_for_name("Osamotnienie") == "waagh"
    assert find_definition("waagh", "en").name == "Isolation"


def test_patrols_are_playable():
    engine = create_engine(f"sqlite:///file:{STARTER.as_posix()}?mode=ro&uri=true")
    try:
        with Session(engine, autoflush=False) as session:
            for roster in session.scalars(select(models.Roster)):
                items = roster.roster_units
                assert 5 <= len(items) <= 8
                assert sum(rules.unit_is_hero(item.unit, item) for item in items) == 1
                total = costs.roster_total(roster)
                assert 0 < total <= roster.points_limit == PATROL_POINTS
                assert not rules.collect_roster_warnings(roster, total_cost=total)
    finally:
        engine.dispose()
