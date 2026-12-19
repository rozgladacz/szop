"""End-to-end tests for group-level melee crowding: a base unit + its
attached hero share ONE melee pool for the base_size discount, with limits
taken from the BASE unit (not the hero) -- see rosters.py's
_classification_map Phase 1.5 and HANDOFF_rozmiar-podstawki.md decision
"limity z oddzialu bazowego"."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app import models
from app.db import Base
from app.routers import rosters
from app.services import costs


def _session():
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)()


def _world(session):
    user = models.User(username="crowding-tester", password_hash="x")
    ruleset = models.RuleSet(name="Crowding Rules")
    armory = models.Armory(name="Crowding Armory", owner=user)
    session.add_all([user, ruleset, armory])
    session.flush()

    # Pure melee weapon, moderate AP so the per-model cost is meaningfully
    # non-zero (distinguishable from 0 in assertions below).
    blade = models.Weapon(armory=armory, name="Blade", range="", attacks=1, ap=2)
    # Pricier melee weapon for hero fixtures -- higher AP outranks `blade` in
    # melee_crowding_factors's cost-descending sort, so a hero carrying this
    # can "bump" a base-unit model into a worse discount tier when pooled
    # (proves pooling re-ranks by VALUE across the group, not just position).
    great_blade = models.Weapon(armory=armory, name="Great Blade", range="", attacks=1, ap=4)
    session.add_all([blade, great_blade])
    session.flush()

    army = models.Army(name="Crowding Army", owner=user, ruleset=ruleset, armory=armory)
    session.add(army)
    session.flush()

    bohater = models.Ability(name="Bohater", type="passive", description="")
    session.add(bohater)
    session.flush()

    return SimpleNamespace(
        user=user, ruleset=ruleset, armory=armory, blade=blade,
        great_blade=great_blade, army=army, bohater=bohater,
    )


def _unit(session, w, *, name, toughness, base_size, typical_models=1, weapon=None):
    weapon = weapon or w.blade
    unit = models.Unit(
        army=w.army, name=name, quality=4, defense=4, toughness=toughness,
        base_size=base_size, typical_models=typical_models, position=0,
        default_weapon=weapon,
    )
    session.add(unit)
    session.flush()
    session.add(
        models.UnitWeapon(
            unit=unit, weapon=weapon, is_default=True, default_count=1,
            is_primary=True, position=0,
        )
    )
    session.flush()
    return unit


def _hero_unit(session, w, *, base_size="srednia", weapon=None):
    unit = _unit(session, w, name="Kapitan", toughness=1, base_size=base_size, weapon=weapon)
    session.add(models.UnitAbility(unit=unit, ability=w.bohater, position=0))
    session.flush()
    return unit


def test_group_pools_hero_into_base_units_melee_crowding():
    session = _session()
    try:
        w = _world(session)
        # duza: limit1=2, limit2=4. Hero carries a PRICIER weapon than the
        # base troopers, so pooling must re-rank by VALUE across the group:
        # the hero's model outranks (stays full price) while "stealing" one
        # of the base unit's full-price slots -- the base unit's OWN 5 models
        # (all identical "Blade") would otherwise occupy ranks 1-2 (full),
        # 3-4 (half), 5 (tenth) standalone; pooled, the hero's "Great Blade"
        # takes rank 1, pushing the base unit's models to ranks 2 (full),
        # 3-4 (half), 5-6 (tenth) -- one fewer full-price slot for the base
        # unit than standalone.
        base_unit = _unit(session, w, name="Grunts", toughness=3, base_size="duza", typical_models=5)
        hero_unit = _hero_unit(session, w, base_size="mala", weapon=w.great_blade)  # own base_size must be ignored

        roster = models.Roster(name="Test Roster", army=w.army, owner=w.user)
        session.add(roster)
        session.flush()
        base_ru = models.RosterUnit(roster=roster, unit=base_unit, count=5, position=0)
        session.add(base_ru)
        session.flush()
        hero_ru = models.RosterUnit(
            roster=roster, unit=hero_unit, count=1, position=1,
            parent_roster_unit_id=base_ru.id,
        )
        session.add(hero_ru)
        session.flush()

        blade_cost = costs.weapon_cost_components(w.blade, 4, [])["melee"]
        great_blade_cost = costs.weapon_cost_components(w.great_blade, 4, [])["melee"]
        assert great_blade_cost > blade_cost  # sanity: fixture assumption holds

        base_loadout = rosters._roster_unit_loadout(base_ru)
        hero_loadout = rosters._roster_unit_loadout(hero_ru)

        # --- Pooled (grouped) computation ---
        classifications, totals_by_id = rosters._classification_map(
            [base_ru, hero_ru], {base_ru.id: base_loadout, hero_ru.id: hero_loadout}
        )
        base_role = classifications[base_ru.id]["slug"]
        hero_role = classifications[hero_ru.id]["slug"]
        base_total_pooled = totals_by_id[base_ru.id][base_role]
        hero_total_pooled = totals_by_id[hero_ru.id][hero_role]

        # Five bases at effective T=3.75 plus the attached hero at T=1.25.
        # The base category maximum is on a trooper; the melee maximum is
        # on the hero. The troopers get ranks 2 through 6 after pooling.
        assert base_role == hero_role == "wojownik"
        assert base_total_pooled == pytest.approx(18.75 * 5.2 + 2 * blade_cost * 2.2, abs=0.01)
        assert hero_total_pooled == pytest.approx(6.25 + 2 * great_blade_cost * 1.2, abs=0.01)
    finally:
        session.close()


def test_group_pooling_uses_base_unit_base_size_not_hero_own_size():
    """A hero with base_size='duza' attached to a 'mala' base unit must NOT
    tighten the pool's limits -- limits always come from the base unit."""
    session = _session()
    try:
        w = _world(session)
        # mala: limit1=8, limit2=12 -- 5 base + 1 hero = 6, well under limit1.
        base_unit = _unit(session, w, name="Grunts", toughness=1, base_size="mala", typical_models=5)
        hero_unit = _hero_unit(session, w, base_size="duza")  # tight limits, must be ignored

        roster = models.Roster(name="Test Roster", army=w.army, owner=w.user)
        session.add(roster)
        session.flush()
        base_ru = models.RosterUnit(roster=roster, unit=base_unit, count=5, position=0)
        session.add(base_ru)
        session.flush()
        hero_ru = models.RosterUnit(
            roster=roster, unit=hero_unit, count=1, position=1,
            parent_roster_unit_id=base_ru.id,
        )
        session.add(hero_ru)
        session.flush()

        base_loadout = rosters._roster_unit_loadout(base_ru)
        hero_loadout = rosters._roster_unit_loadout(hero_ru)

        classifications, totals_by_id = rosters._classification_map(
            [base_ru, hero_ru], {base_ru.id: base_loadout, hero_ru.id: hero_loadout}
        )
        base_role = classifications[base_ru.id]["slug"]
        hero_role = classifications[hero_ru.id]["slug"]
        base_total_pooled = totals_by_id[base_ru.id][base_role]
        hero_total_pooled = totals_by_id[hero_ru.id][hero_role]

        # All six get full melee prices with the anchor's small bases. One
        # model gets the group premium in a tie, assigned to the anchor.
        blade = costs.weapon_cost_components(w.blade, 4, [])["melee"]
        assert base_role == hero_role == "wojownik"
        assert base_total_pooled == pytest.approx((6.25 + 2 * blade) * 5.075, abs=0.01)
        assert hero_total_pooled == pytest.approx(6.25 + 2 * blade, abs=0.01)
    finally:
        session.close()


def test_standalone_unit_without_hero_unaffected_by_pooling_phase():
    """A lone unit (no parent, no attached heroes) must go through Phase 1.5
    as a no-op -- its Phase 1 standalone totals are used unchanged."""
    session = _session()
    try:
        w = _world(session)
        base_unit = _unit(session, w, name="Grunts", toughness=3, base_size="duza", typical_models=8)

        roster = models.Roster(name="Test Roster", army=w.army, owner=w.user)
        session.add(roster)
        session.flush()
        base_ru = models.RosterUnit(roster=roster, unit=base_unit, count=8, position=0)
        session.add(base_ru)
        session.flush()

        base_loadout = rosters._roster_unit_loadout(base_ru)
        classifications, totals_by_id = rosters._classification_map(
            [base_ru], {base_ru.id: base_loadout}
        )
        role = classifications[base_ru.id]["slug"]
        pooled_total = totals_by_id[base_ru.id][role]

        standalone_quote = costs.calculate_roster_unit_quote(base_unit, base_loadout, 8)
        assert round(pooled_total, 2) == round(standalone_quote["selected_total"], 2)
    finally:
        session.close()
