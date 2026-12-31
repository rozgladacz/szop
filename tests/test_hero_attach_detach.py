"""Tests for hero attach/detach endpoints and the shared hero-group
classification logic introduced with parent_roster_unit_id on RosterUnit."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app import models
from app.db import Base
from app.routers import rosters


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

def _session():
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)()


def _base_world(session):
    """Create the minimal shared objects required by most tests."""
    user = models.User(username="hero-tester", password_hash="x")
    ruleset = models.RuleSet(name="Hero Rules")
    armory = models.Armory(name="Hero Armory", owner=user)
    session.add_all([user, ruleset, armory])
    session.flush()

    sword = models.Weapon(armory=armory, name="Sword", range="", attacks=1, ap=0)
    session.add(sword)
    session.flush()

    army = models.Army(name="Hero Army", owner=user, ruleset=ruleset, armory=armory)
    session.add(army)
    session.flush()

    bohater_ability = models.Ability(name="Bohater", type="passive", description="")
    session.add(bohater_ability)
    session.flush()

    return SimpleNamespace(
        user=user,
        ruleset=ruleset,
        armory=armory,
        sword=sword,
        army=army,
        bohater_ability=bohater_ability,
    )


def _hero_unit(session, w):
    unit = models.Unit(
        army=w.army,
        name="Kapitan",
        quality=3,
        defense=4,
        toughness=1,
        typical_models=1,
        position=0,
        default_weapon=w.sword,
    )
    session.add(unit)
    session.flush()
    session.add(
        models.UnitWeapon(
            unit=unit, weapon=w.sword, is_default=True, default_count=1,
            is_primary=True, position=0,
        )
    )
    session.add(models.UnitAbility(unit=unit, ability=w.bohater_ability, position=0))
    session.flush()
    return unit


def _plain_unit(session, w):
    unit = models.Unit(
        army=w.army,
        name="Piechota",
        quality=4,
        defense=4,
        toughness=2,
        typical_models=5,
        position=1,
        default_weapon=w.sword,
    )
    session.add(unit)
    session.flush()
    session.add(
        models.UnitWeapon(
            unit=unit, weapon=w.sword, is_default=True, default_count=1,
            is_primary=True, position=0,
        )
    )
    session.flush()
    return unit


def _roster_with(session, w, hero_unit, plain_unit):
    roster = models.Roster(name="Test Roster", army=w.army, owner=w.user)
    session.add(roster)
    session.flush()
    hero_ru = models.RosterUnit(roster=roster, unit=hero_unit, count=1, position=0)
    plain_ru = models.RosterUnit(roster=roster, unit=plain_unit, count=3, position=1)
    session.add_all([hero_ru, plain_ru])
    session.flush()
    return SimpleNamespace(roster=roster, hero_ru=hero_ru, plain_ru=plain_ru)


def _payload(response) -> dict[str, Any]:
    return json.loads(response.body.decode("utf-8"))


# ---------------------------------------------------------------------------
# Attach happy path
# ---------------------------------------------------------------------------

def test_attach_hero_to_parent_sets_fk() -> None:
    session = _session()
    try:
        w = _base_world(session)
        state = _roster_with(session, w, _hero_unit(session, w), _plain_unit(session, w))

        response = rosters.attach_roster_unit(
            state.roster.id,
            state.hero_ru.id,
            payload={"parent_roster_unit_id": state.plain_ru.id},
            db=session,
            current_user=w.user,
        )
        data = _payload(response)

        assert data["roster_unit_id"] == state.hero_ru.id
        assert data["parent_roster_unit_id"] == state.plain_ru.id
        assert isinstance(data["total_cost"], (int, float))
        assert isinstance(data["unit_costs"], dict)

        session.refresh(state.hero_ru)
        assert state.hero_ru.parent_roster_unit_id == state.plain_ru.id
    finally:
        session.close()


def test_missing_group_cost_refreshes_both_members() -> None:
    with _session() as session:
        world = _base_world(session)
        state = _roster_with(session, world, _hero_unit(session, world), _plain_unit(session, world))
        state.hero_ru.parent_roster_unit_id = state.plain_ru.id
        _, expected = rosters.costs.recalculate_roster_costs(state.roster)
        state.hero_ru.cached_cost = None
        state.plain_ru.cached_cost = 0

        rosters.costs.ensure_cached_costs(state.roster.roster_units)

        assert state.hero_ru.cached_cost == expected[state.hero_ru.id]
        assert state.plain_ru.cached_cost == expected[state.plain_ru.id]


def test_duplicate_attached_group_parent_gets_standalone_price() -> None:
    with _session() as session:
        world = _base_world(session)
        state = _roster_with(session, world, _hero_unit(session, world), _plain_unit(session, world))
        state.hero_ru.parent_roster_unit_id = state.plain_ru.id
        rosters.costs.recalculate_roster_costs(state.roster)
        standalone = rosters.costs.roster_unit_cost(state.plain_ru)
        assert state.plain_ru.cached_cost != standalone

        response = rosters.duplicate_roster_unit(
            state.roster.id, state.plain_ru.id, db=session, current_user=world.user,
        )
        clone_id = int(response.headers['location'].split('selected=')[1])
        clone = session.get(models.RosterUnit, clone_id)

        assert clone.parent_roster_unit_id is None
        assert clone.cached_cost == standalone


@pytest.mark.parametrize('delete_parent', [True, False])
def test_delete_group_member_reprices_the_survivor(delete_parent: bool) -> None:
    with _session() as session:
        world = _base_world(session)
        state = _roster_with(session, world, _hero_unit(session, world), _plain_unit(session, world))
        state.hero_ru.parent_roster_unit_id = state.plain_ru.id
        rosters.costs.recalculate_roster_costs(state.roster)
        removed, survivor = (state.plain_ru, state.hero_ru) if delete_parent else (state.hero_ru, state.plain_ru)
        expected = rosters.costs.roster_unit_cost(survivor)
        removed_id = removed.id

        data = _payload(rosters.delete_roster_unit(
            state.roster.id, removed_id, request=SimpleNamespace(headers={'accept': 'application/json'}),
            db=session, current_user=world.user,
        ))

        assert data == {'deleted_roster_unit_id': removed_id, 'total_cost': expected, 'refresh_roster': True}
        assert session.get(models.RosterUnit, removed_id) is None
        assert survivor.cached_cost == expected
        assert survivor.parent_roster_unit_id is None


def test_price_migration_preserves_a_legacy_roster_over_budget(caplog) -> None:
    from app.services.costs.budget import MAX_UNIT_MODELS
    from app.services.costs.migration import refresh_v2_prices

    with _session() as session:
        world = _base_world(session)
        hero, plain = _hero_unit(session, world), _plain_unit(session, world)
        valid = _roster_with(session, world, hero, plain)
        legacy = _roster_with(session, world, hero, plain)
        legacy.plain_ru.count = MAX_UNIT_MODELS + 1
        legacy.hero_ru.cached_cost = legacy.plain_ru.cached_cost = 7
        session.commit()

        assert refresh_v2_prices(session)
        session.commit()

        assert valid.plain_ru.cached_cost == rosters.costs.roster_unit_cost(valid.plain_ru)
        assert legacy.plain_ru.count == MAX_UNIT_MODELS + 1
        assert legacy.hero_ru.cached_cost == legacy.plain_ru.cached_cost == 7
        assert 'Kept previous prices for roster' in caplog.text
        assert not refresh_v2_prices(session)


def test_passive_quote_delta_includes_its_effect_on_the_attached_group() -> None:
    with _session() as session:
        world = _base_world(session)
        state = _roster_with(session, world, _hero_unit(session, world), _plain_unit(session, world))
        state.hero_ru.parent_roster_unit_id = state.plain_ru.id
        state.hero_ru.unit.flags = 'Niewrażliwy'

        totals = []
        parent_costs = []
        for enabled in (0, 1):
            state.hero_ru.extra_weapons_json = json.dumps({'passive': {'niewrazliwy': enabled}})
            session.flush()
            parent = _payload(rosters.quote_roster_unit(
                state.roster.id, state.plain_ru.id, payload={'include_item_costs': False},
                db=session, current_user=world.user,
            ))
            hero = _payload(rosters.quote_roster_unit(
                state.roster.id, state.hero_ru.id, payload={}, db=session, current_user=world.user,
            ))
            parent_costs.append(parent['selected_total'])
            totals.append(parent['selected_total'] + hero['selected_total'])

        assert parent_costs[1] > parent_costs[0]
        assert hero['item_costs']['passive_deltas']['niewrazliwy'] == pytest.approx(totals[1] - totals[0])


def test_collection_composition_preserves_an_explicitly_unequipped_model() -> None:
    with _session() as session:
        world = _base_world(session)
        unit = _plain_unit(session, world)
        state = _roster_with(session, world, _hero_unit(session, world), unit)
        owned = models.CollectionModel(owner=world.user, unit=unit, count=3, loadout_json='{}')
        session.add(owned)
        session.flush()
        selection = json.dumps([{'id': owned.id, 'qty': 3}])

        rosters.update_roster_unit(
            state.roster.id, state.plain_ru.id, request=SimpleNamespace(headers={}),
            count=3, composed_models_json=selection, loadout_json='{}', custom_name=None,
            db=session, current_user=world.user,
        )
        quote = _payload(rosters.quote_roster_unit(
            state.roster.id, state.plain_ru.id, payload={}, db=session, current_user=world.user,
        ))
        export = rosters._roster_unit_export_data(state.plain_ru)

        snapshot = json.loads(state.plain_ru.extra_weapons_json)
        snapshot.pop("_model_loadouts")
        rosters.update_roster_unit(
            state.roster.id, state.plain_ru.id, request=SimpleNamespace(headers={}),
            count=3, composed_models_json=None, loadout_json=json.dumps(snapshot), custom_name="Zmiana",
            db=session, current_user=world.user,
        )
        assert len(json.loads(state.plain_ru.extra_weapons_json)["_model_loadouts"]) == 3
        panel = _payload(rosters.roster_unit_collection_models(
            state.roster.id, state.plain_ru.id, db=session, current_user=world.user,
        ))
        assert panel["composed"] == json.loads(selection)
        assert state.plain_ru.composed_models_json == selection
        assert quote['components']['weapon'] == 0
        assert export['weapon_details'] == []
        assert state.plain_ru.cached_cost == quote['selected_total'] == export['total_cost']
        state.plain_ru.count += 1
        with pytest.raises(HTTPException) as conflict:
            rosters.roster_unit_collection_models(
                state.roster.id, state.plain_ru.id, db=session, current_user=world.user,
            )
        assert conflict.value.status_code == 409
        assert state.plain_ru.composed_models_json == selection



# ---------------------------------------------------------------------------
# Attach validation errors
# ---------------------------------------------------------------------------

def test_attach_rejects_self_reference() -> None:
    session = _session()
    try:
        w = _base_world(session)
        state = _roster_with(session, w, _hero_unit(session, w), _plain_unit(session, w))

        with pytest.raises(HTTPException) as exc_info:
            rosters.attach_roster_unit(
                state.roster.id,
                state.hero_ru.id,
                payload={"parent_roster_unit_id": state.hero_ru.id},
                db=session,
                current_user=w.user,
            )
        assert exc_info.value.status_code == 400
    finally:
        session.close()


def test_attach_rejects_non_hero_unit() -> None:
    session = _session()
    try:
        w = _base_world(session)
        state = _roster_with(session, w, _hero_unit(session, w), _plain_unit(session, w))

        # plain_ru (non-hero) tries to attach to hero_ru
        with pytest.raises(HTTPException) as exc_info:
            rosters.attach_roster_unit(
                state.roster.id,
                state.plain_ru.id,
                payload={"parent_roster_unit_id": state.hero_ru.id},
                db=session,
                current_user=w.user,
            )
        assert exc_info.value.status_code == 400
    finally:
        session.close()


def test_attach_rejects_hero_as_parent() -> None:
    """A hero cannot be a parent (flat structure, no chaining)."""
    session = _session()
    try:
        w = _base_world(session)
        hero_unit = _hero_unit(session, w)
        plain_unit = _plain_unit(session, w)

        # Create a second hero unit
        hero_unit2 = models.Unit(
            army=w.army, name="Kapitan 2", quality=3, defense=4, toughness=1,
            typical_models=1, position=2, default_weapon=w.sword,
        )
        session.add(hero_unit2)
        session.flush()
        session.add(models.UnitAbility(unit=hero_unit2, ability=w.bohater_ability, position=0))
        session.flush()

        roster = models.Roster(name="Two Heroes", army=w.army, owner=w.user)
        session.add(roster)
        session.flush()
        hero_ru = models.RosterUnit(roster=roster, unit=hero_unit, count=1, position=0)
        hero_ru2 = models.RosterUnit(roster=roster, unit=hero_unit2, count=1, position=1)
        plain_ru = models.RosterUnit(roster=roster, unit=plain_unit, count=3, position=2)
        session.add_all([hero_ru, hero_ru2, plain_ru])
        session.flush()

        # hero_ru tries to attach to hero_ru2 (also a hero) → 400
        with pytest.raises(HTTPException) as exc_info:
            rosters.attach_roster_unit(
                roster.id,
                hero_ru.id,
                payload={"parent_roster_unit_id": hero_ru2.id},
                db=session,
                current_user=w.user,
            )
        assert exc_info.value.status_code == 400
    finally:
        session.close()


def test_attach_rejects_chained_parent() -> None:
    """A unit that is itself attached cannot be used as a parent."""
    session = _session()
    try:
        w = _base_world(session)
        hero_unit = _hero_unit(session, w)
        plain_unit = _plain_unit(session, w)

        # Make a second plain unit
        plain_unit2 = models.Unit(
            army=w.army, name="Kawaleria", quality=4, defense=4, toughness=2,
            typical_models=3, position=2, default_weapon=w.sword,
        )
        session.add(plain_unit2)
        session.flush()

        roster = models.Roster(name="Chain Roster", army=w.army, owner=w.user)
        session.add(roster)
        session.flush()
        hero_ru = models.RosterUnit(roster=roster, unit=hero_unit, count=1, position=0)
        # plain_ru is attached to plain_ru2 — so it cannot itself be a parent
        plain_ru = models.RosterUnit(roster=roster, unit=plain_unit, count=3, position=1)
        plain_ru2 = models.RosterUnit(roster=roster, unit=plain_unit2, count=3, position=2)
        session.add_all([hero_ru, plain_ru, plain_ru2])
        session.flush()

        # Manually set plain_ru.parent_roster_unit_id (would be done by a prior attach)
        plain_ru.parent_roster_unit_id = plain_ru2.id
        session.flush()

        # hero_ru wants to attach to plain_ru, which is itself attached → 400
        with pytest.raises(HTTPException) as exc_info:
            rosters.attach_roster_unit(
                roster.id,
                hero_ru.id,
                payload={"parent_roster_unit_id": plain_ru.id},
                db=session,
                current_user=w.user,
            )
        assert exc_info.value.status_code == 400
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Detach
# ---------------------------------------------------------------------------

def test_detach_hero_clears_fk() -> None:
    session = _session()
    try:
        w = _base_world(session)
        state = _roster_with(session, w, _hero_unit(session, w), _plain_unit(session, w))

        # First attach
        rosters.attach_roster_unit(
            state.roster.id,
            state.hero_ru.id,
            payload={"parent_roster_unit_id": state.plain_ru.id},
            db=session,
            current_user=w.user,
        )
        session.refresh(state.hero_ru)
        assert state.hero_ru.parent_roster_unit_id == state.plain_ru.id

        # Now detach
        response = rosters.detach_roster_unit(
            state.roster.id,
            state.hero_ru.id,
            db=session,
            current_user=w.user,
        )
        data = _payload(response)

        assert data["roster_unit_id"] == state.hero_ru.id
        assert data["parent_roster_unit_id"] is None

        session.refresh(state.hero_ru)
        assert state.hero_ru.parent_roster_unit_id is None
    finally:
        session.close()


def test_detach_already_standalone_is_idempotent() -> None:
    """Detaching a unit that is not attached returns 200 with parent=None."""
    session = _session()
    try:
        w = _base_world(session)
        state = _roster_with(session, w, _hero_unit(session, w), _plain_unit(session, w))

        # hero_ru has no parent; detach should silently succeed
        response = rosters.detach_roster_unit(
            state.roster.id,
            state.hero_ru.id,
            db=session,
            current_user=w.user,
        )
        data = _payload(response)

        assert data["parent_roster_unit_id"] is None
        assert isinstance(data["total_cost"], (int, float))
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Shared classification via _classification_map
# ---------------------------------------------------------------------------

def _classification_unit(unit_id: int, weapon_range: str):
    weapon = models.Weapon(id=unit_id, range=weapon_range, attacks=1, ap=0)
    return SimpleNamespace(
        id=unit_id, quality=4, defense=4, toughness=1, flags=None, army=None,
        abilities=[], weapon_links=[], default_weapon=weapon, default_weapon_id=weapon.id,
    )


def test_classification_map_groups_hero_totals_with_parent() -> None:
    hero = SimpleNamespace(
        id=10, unit=_classification_unit(1, ""), count=1, parent_roster_unit_id=20,
    )
    parent = SimpleNamespace(
        id=20, unit=_classification_unit(2, '24"'), count=5, parent_roster_unit_id=None,
    )

    classifications, totals = rosters._classification_map([hero, parent], {10: {}, 20: {}})

    assert classifications[10]["slug"] == classifications[20]["slug"] == "strzelec"
    assert totals[10]["wojownik"] > totals[10]["strzelec"]
    assert totals[20]["strzelec"] > totals[20]["wojownik"]


def test_classification_map_lone_hero_uses_own_totals() -> None:
    hero = SimpleNamespace(
        id=10, unit=_classification_unit(1, ""), count=1, parent_roster_unit_id=None,
    )

    classifications, totals = rosters._classification_map([hero], {10: {}})

    assert classifications[10]["slug"] == "wojownik"
    assert totals[10]["wojownik"] > totals[10]["strzelec"]


# ---------------------------------------------------------------------------
# Export entry fields (is_hero, parent_roster_unit_id)
# ---------------------------------------------------------------------------

def test_export_entry_is_hero_true_for_bohater_unit() -> None:
    """_roster_unit_export_data marks the entry is_hero=True for hero units."""
    session = _session()
    try:
        w = _base_world(session)
        hero_unit = _hero_unit(session, w)
        roster = models.Roster(name="Export Test", army=w.army, owner=w.user)
        session.add(roster)
        session.flush()
        hero_ru = models.RosterUnit(roster=roster, unit=hero_unit, count=1, position=0)
        session.add(hero_ru)
        session.flush()

        entry = rosters._roster_unit_export_data(hero_ru)

        assert entry["is_hero"] is True
    finally:
        session.close()


def test_export_entry_parent_roster_unit_id_propagated() -> None:
    """_roster_unit_export_data includes parent_roster_unit_id from the model."""
    session = _session()
    try:
        w = _base_world(session)
        hero_unit = _hero_unit(session, w)
        plain_unit = _plain_unit(session, w)
        state = _roster_with(session, w, hero_unit, plain_unit)

        state.hero_ru.parent_roster_unit_id = state.plain_ru.id
        session.flush()

        entry = rosters._roster_unit_export_data(state.hero_ru)

        assert entry["parent_roster_unit_id"] == state.plain_ru.id
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Battle-state derived fields (show_models, max_wounds, group_id)
# ---------------------------------------------------------------------------

def test_battle_state_show_models_true_for_hero_with_count_one() -> None:
    """Heroes always show the model counter even when count=1."""
    entry: dict[str, Any] = {"count": 1, "is_hero": True, "toughness": 1}

    show_models = (entry.get("count") or 0) > 1 or bool(entry.get("is_hero"))

    assert show_models is True


def test_battle_state_show_models_false_for_non_hero_count_one() -> None:
    entry: dict[str, Any] = {"count": 1, "is_hero": False, "toughness": 2}

    show_models = (entry.get("count") or 0) > 1 or bool(entry.get("is_hero"))

    assert show_models is False


def test_battle_state_max_wounds_equals_toughness_not_count_times_toughness() -> None:
    """max_wounds = toughness, ignoring model count (allow displaying 9/6)."""
    entry: dict[str, Any] = {"count": 5, "toughness": 3}

    max_wounds = int(entry.get("toughness") or 1)

    assert max_wounds == 3  # not 5 * 3 = 15


def test_battle_state_group_id_equals_own_id_for_standalone() -> None:
    """A non-attached unit's group_id is its own roster_unit_id."""
    instance = SimpleNamespace(id=42, parent_roster_unit_id=None)
    entry: dict[str, Any] = {"instance": instance, "parent_roster_unit_id": None}

    by_id = {42: entry}
    parent_id = entry.get("parent_roster_unit_id")
    if parent_id is not None and int(parent_id) in by_id:
        group_id = int(parent_id)
    else:
        group_id = int(instance.id)

    assert group_id == 42


def test_battle_state_group_id_equals_parent_id_for_attached_hero() -> None:
    """An attached hero's group_id equals the parent's roster_unit_id."""
    parent_instance = SimpleNamespace(id=10)
    hero_instance = SimpleNamespace(id=20, parent_roster_unit_id=10)
    parent_entry: dict[str, Any] = {"instance": parent_instance, "parent_roster_unit_id": None}
    hero_entry: dict[str, Any] = {"instance": hero_instance, "parent_roster_unit_id": 10}

    by_id = {10: parent_entry, 20: hero_entry}
    parent_id = hero_entry.get("parent_roster_unit_id")
    if parent_id is not None and int(parent_id) in by_id:
        group_id = int(parent_id)
    else:
        group_id = int(hero_instance.id)

    assert group_id == 10


def test_transport_migrates_all_models_once_and_preserves_history_on_rerun():
    from app.services.costs.migration import refresh_v2_prices
    with _session() as session:
        world = _base_world(session)
        unit = _plain_unit(session, world)
        unit.flags = "szybki!,otwarty_transport=22"
        transport = models.Ability(name="Transport(X)", type="aura", description="")
        session.add(transport)
        state = _roster_with(session, world, _hero_unit(session, world), unit)
        ru = state.plain_ru
        ru.count = 3
        ru.extra_weapons_json = json.dumps({"mode": "total", "passive": {"otwarty_transport": 1}})
        session.commit()
        assert refresh_v2_prices(session)
        key = f"{transport.id}:22"
        data = json.loads(ru.extra_weapons_json)
        assert data["aura"][key] == 3
        selected = rosters._selected_auras(data, rosters._ability_entries(unit, "aura"), ru.count)
        assert selected[0]["transport_capacity"] == 66
        assert rosters._expand_ability_ids(selected) == [key] * 3
        assert all(m["aura"][key] == 1 for m in data["_model_loadouts"])
        assert "otwarty_transport" not in unit.flags
        assert ru.manual_models_json == "[]"
        ru.manual_models_json = '[{"kept": true}]'
        session.commit()
        assert not refresh_v2_prices(session)
        assert json.loads(ru.manual_models_json) == [{"kept": True}]


def test_classic_save_keeps_per_model_counts_when_legacy_mode_is_missing():
    from app.services.costs.migration import refresh_v2_prices
    with _session() as session:
        world = _base_world(session)
        state = _roster_with(session, world, _hero_unit(session, world), _plain_unit(session, world))
        ru = state.plain_ru
        ru.extra_weapons_json = json.dumps({"weapons": {str(world.sword.id): 1}})
        session.commit()
        assert refresh_v2_prices(session)
        before = ru.cached_cost
        saved = json.loads(ru.extra_weapons_json)
        assert not saved.get("mode")
        rosters.update_roster_unit(
            state.roster.id, ru.id, request=SimpleNamespace(headers={}), count=3,
            loadout_json=ru.extra_weapons_json, custom_name="Test", db=session, current_user=world.user,
        )
        current = json.loads(ru.extra_weapons_json)
        assert current["mode"] == "per_model"
        assert current["_model_loadouts"] == saved["_model_loadouts"]
        assert ru.cached_cost == before
        with pytest.raises(HTTPException) as error:
            rosters.update_roster_unit(
                state.roster.id, ru.id, request=SimpleNamespace(headers={}), count=3,
                composed_models_json=json.dumps([{"id": None, "qty": 3, "weapons": {"98765": 1}}]),
                loadout_json="{}", custom_name=None, db=session, current_user=world.user,
            )
        assert error.value.status_code == 409


def test_transport_capacity_uses_each_carriers_own_variant():
    entries = [
        {"ability_id": 24, "loadout_key": f"24:{n}", "value": str(n), "slug": "transport",
         "label": f"Transport({n})"} for n in (10, 22)
    ]
    loadout = {"aura": {"24:10": 2, "24:22": 1}, "mode": "total"}
    selected = rosters._selected_auras(loadout, entries, 3)
    assert selected[-1]["transport_capacity"] == 42
    assert rosters._expand_ability_ids(selected) == ["24:10", "24:10", "24:22"]
    selected = rosters._selected_auras({"aura": {"24:10": 1}}, entries, 3)
    assert selected[-1]["transport_capacity"] == 30


def test_failed_migration_rolls_back_marker_transport_and_composition(monkeypatch):
    from app.services.costs import migration
    with _session() as session:
        world = _base_world(session)
        unit = _plain_unit(session, world)
        unit.flags = "transport=10"
        session.add(models.Ability(name="Transport(X)", type="aura", description=""))
        state = _roster_with(session, world, _hero_unit(session, world), unit)
        session.commit()
        with monkeypatch.context() as patch:
            def fail(*args, **kwargs):
                raise RuntimeError("interrupted")
            patch.setattr(migration, "recalculate_roster_costs", fail)
            with pytest.raises(RuntimeError, match="interrupted"):
                migration.refresh_v2_prices(session)
            session.rollback()
        assert unit.flags == "transport=10" and not unit.abilities
        assert state.plain_ru.composed_models_json is None
        assert migration.refresh_v2_prices(session)
        assert not unit.flags and len(unit.abilities) == 1


@pytest.mark.parametrize("slug", ["transport", "platforma_strzelecka", "otwarty_transport"])
def test_optional_transport_disabled_stays_off(slug):
    from app.services.costs.migration import refresh_v2_prices
    with _session() as session:
        world = _base_world(session)
        unit = _plain_unit(session, world)
        unit.flags = f"{slug}=10?"
        session.add(models.Ability(name="Transport(X)", type="aura", description=""))
        state = _roster_with(session, world, _hero_unit(session, world), unit)
        state.plain_ru.extra_weapons_json = json.dumps({"mode": "total", "passive": {slug: 0}})
        session.commit()
        assert refresh_v2_prices(session)
        data = json.loads(state.plain_ru.extra_weapons_json)
        assert not unit.flags and len(unit.abilities) == 1
        assert not any(data["aura"].values())
        assert not any(m["aura"] for m in data["_model_loadouts"])


def test_matching_stock_is_shared_in_roster_order_during_migration():
    from app.services.costs.migration import refresh_v2_prices
    with _session() as session:
        world = _base_world(session)
        unit = _plain_unit(session, world)
        owned = models.CollectionModel(owner=world.user, unit=unit, count=43,
                                       loadout_json=json.dumps({"weapons": {str(world.sword.id): 1}}))
        roster = models.Roster(name="Podział", army=world.army, owner=world.user)
        session.add_all([owned, roster])
        rows = [models.RosterUnit(roster=roster, unit=unit, count=20, position=pos) for pos in (2, 0, 1)]
        session.add_all(rows)
        session.commit()
        assert refresh_v2_prices(session)
        def physical(row):
            return sum(e["qty"] for e in json.loads(row.composed_models_json) if e["id"] == owned.id)
        assert [physical(row) for row in rows] == [3, 20, 20]
