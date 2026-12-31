from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.services import costs


def _weapon(weapon_id: int, *, ap: int = 1) -> SimpleNamespace:
    return SimpleNamespace(
        id=weapon_id,
        range='18"',
        attacks=1,
        ap=ap,
        tags="",
        parent=None,
    )


def _unit() -> SimpleNamespace:
    base_weapon = _weapon(101)
    return SimpleNamespace(
        quality=4,
        defense=4,
        toughness=1,
        flags="Wojownik",
        army=None,
        abilities=[],
        weapon_links=[
            SimpleNamespace(
                weapon_id=101,
                weapon=base_weapon,
                is_default=True,
                default_count=1,
            )
        ],
        default_weapon=base_weapon,
        default_weapon_id=101,
    )


def test_calculate_roster_unit_quote_returns_contract_fields() -> None:
    quote = costs.calculate_roster_unit_quote(_unit(), loadout={}, count=3)

    assert quote["cost_engine_version"] == costs.COST_ENGINE_VERSION
    assert quote["selected_role"] in {"wojownik", "strzelec"}
    assert set(quote["components"]) == {
        "base", "weapon", "active", "aura", "passive", "melee_crowding",
    }
    assert quote["selected_total"] == max(quote["warrior_total"], quote["shooter_total"])


def test_v2_assault_weapon_uses_a_different_quality_in_each_mode() -> None:
    unit = _unit()
    unit.flags = "Strzela(3),Walczy(5)"
    unit.default_weapon.tags = "Szturmowa"
    unit.default_weapon.ap = 0

    quote = costs.calculate_roster_unit_quote(unit, count=1)

    assert quote["attack_qualities"] == {"ranged": 3, "melee": 5}
    assert quote["selected_role"] == "strzelec"
    # One ranged attack at 3+ contributes 3.40, a melee attack at 5+
    # contributes 1.02. Classification doubles only the ranged category.
    assert quote["item_costs"]["weapons"]["101"] == pytest.approx(7.82)
    assert quote["components"]["weapon"] == pytest.approx(7.82 * 1.0125, abs=0.01)


def test_v2_group_bonus_respects_a_saved_model_loadout() -> None:
    unit = _unit()
    loadout = {"mode": "total", "weapons": {"101": 2}}
    models = [
        {"weapons": {"101": 2}, "active": {}, "aura": {}},
        {"weapons": {}, "active": {}, "aura": {}},
    ]
    aggregate = costs.calculate_roster_unit_quote(unit, loadout, count=2)
    composed = costs.calculate_roster_unit_quote(unit, loadout, count=2, model_loadouts=models)

    assert aggregate["components"]["weapon"] == pytest.approx(2 * 3.36 * (2 + 0.025), abs=0.01)
    assert composed["components"]["weapon"] == pytest.approx(2 * 3.36 * 2 * 1.025, abs=0.01)


@pytest.mark.parametrize('mode,count', [('per_model', 1), ('per_model', 3), ('total', 3)])
@pytest.mark.parametrize('optional', [False, True])
@pytest.mark.parametrize('flying', [False, True])
def test_transport_quote_toggle_and_item_delta_include_passive_mobility(mode, count, optional, flying):
    unit = _unit()
    unit.toughness = 9
    unit.flags = f'samolot!,transport=11{"?" if optional else ""}'
    loadout = {'mode': mode, 'passive': {'samolot': int(flying)}}
    quotes = [costs.calculate_roster_unit_quote(
        unit, loadout={**loadout, 'passive': {**loadout['passive'], 'transport': enabled}},
        count=count, include_item_costs=True,
    ) for enabled in (0, 1)]
    expected = 11 * (4 if flying else 1) * (count + 9 * 1.25 * count / 100)
    assert quotes[1]['selected_total'] - quotes[0]['selected_total'] == pytest.approx(expected, abs=0.01)
    for quote in quotes:
        assert quote['item_costs']['passive_deltas']['transport'] == pytest.approx(expected, abs=0.01)
    unit.flags = 'samolot!'
    without = costs.calculate_roster_unit_quote(unit, loadout=loadout, count=count)
    assert quotes[0]['selected_total'] == without['selected_total']


def test_calculate_roster_unit_quote_normalizes_loadout() -> None:
    raw_loadout = {
        "mode": "TOTAL",
        "weapons": {"101": 2, "999": 5, "bad": 3},
        "active": {"22": 1},
        "aura": {"31": 1},
        "passive": {"wojownik": 1, "unknown": 1},
    }

    quote = costs.calculate_roster_unit_quote(_unit(), loadout=raw_loadout, count=2)

    normalized = quote["loadout"]
    assert normalized["mode"] == "total"
    assert normalized["weapons"] == {"101": 2}
    assert normalized["active"] == {}
    assert normalized["aura"] == {}
    assert normalized["passive"] == {"wojownik": 1}


def test_calculate_roster_unit_quote_uses_selected_role_variant_components() -> None:
    quote = costs.calculate_roster_unit_quote(_unit(), loadout={}, count=1)

    assert quote["selected_total"] == quote["shooter_total"]
    assert quote["selected_role"] == "strzelec"

    assert quote["components"]["base"] == pytest.approx(6.25 * 1.0125, abs=0.01)
    assert quote["components"]["weapon"] == pytest.approx(3.36 * 2 * 1.0125, abs=0.01)
    assert round(sum(quote["components"].values()), 2) == quote["shooter_total"]


def test_calculate_roster_unit_quote_preserves_totals_for_suffixed_loadout_keys() -> None:
    default_weapon = _weapon(101, ap=1)
    heavy_weapon = _weapon(102, ap=3)
    active_ability = SimpleNamespace(id=201, name="Scout", type="active", cost_hint=3, config_json=None)
    aura_ability = SimpleNamespace(id=202, name="Fear", type="aura", cost_hint=2, config_json=None)
    unit = SimpleNamespace(
        quality=4,
        defense=4,
        toughness=1,
        flags="Wojownik",
        army=None,
        abilities=[
            SimpleNamespace(ability=active_ability, params_json='{"value": "banner"}', unit=None),
            SimpleNamespace(ability=aura_ability, params_json='{"value": "fearful"}', unit=None),
        ],
        weapon_links=[
            SimpleNamespace(weapon_id=101, weapon=default_weapon, is_default=True, default_count=1),
            SimpleNamespace(weapon_id=102, weapon=heavy_weapon, is_default=False, default_count=0),
        ],
        default_weapon=default_weapon,
        default_weapon_id=101,
    )
    loadout = {
        "mode": "per_model",
        "weapons": {"101": 1, "102:alt_profile": 2},
        "active": {"201:banner": 1},
        "aura": {"202:fearful": 1},
    }
    quote = costs.calculate_roster_unit_quote(unit, loadout=loadout, count=2)
    assert quote["loadout"]["weapons"] == {"101": 1, "102:alt_profile": 2}
    assert quote["components"]["weapon"] == pytest.approx(2 * (3.36 + 2 * 5.04) * 2.025, abs=0.01)
    assert quote["components"]["active"] == pytest.approx(3 * 2.025, abs=0.01)
    assert quote["components"]["aura"] == pytest.approx(2 * 2.025, abs=0.01)


@pytest.mark.parametrize("mode", ["per_model", "total"])
def test_calculate_roster_unit_quote_premiums_for_massive_unit(mode: str) -> None:
    default_weapon = _weapon(101, ap=1)
    heavy_weapon = _weapon(102, ap=3)
    active_ability = SimpleNamespace(id=201, name="Scout", type="active", cost_hint=3, config_json=None)
    aura_ability = SimpleNamespace(id=202, name="Fear", type="aura", cost_hint=2, config_json=None)
    unit = SimpleNamespace(
        quality=4,
        defense=4,
        toughness=1,
        flags="Wojownik,Masywny",
        army=None,
        abilities=[
            SimpleNamespace(ability=active_ability, params_json='{"value": "banner"}', unit=None),
            SimpleNamespace(ability=aura_ability, params_json='{"value": "fearful"}', unit=None),
        ],
        weapon_links=[
            SimpleNamespace(weapon_id=101, weapon=default_weapon, is_default=True, default_count=1),
            SimpleNamespace(weapon_id=102, weapon=heavy_weapon, is_default=False, default_count=0),
        ],
        default_weapon=default_weapon,
        default_weapon_id=101,
    )
    loadout = {
        "mode": mode,
        "weapons": {"101:base": 1, "102:alt": 2},
        "active": {"201:banner": 2},
        "aura": {"202:fearful": 1},
    }

    quote = costs.calculate_roster_unit_quote(unit, loadout=loadout, count=3)
    # In total mode the two heavy weapons go to separate models. In per_model
    # every model carries both heavy weapons and the default weapon.
    if mode == "total":
        weapon = 2 * (3.36 + 2 * 5.04 + 5.04 * 0.0375)
    else:
        weapon = 2 * (3.36 + 2 * 5.04) * 3.0375
    assert quote["components"]["weapon"] == pytest.approx(weapon, abs=0.01)
    # Masywny counts the two active copies and the aura once across the unit.
    assert quote["components"]["active"] == pytest.approx(6 + 3 * 0.0375, abs=0.01)
    # In total mode the aura is on the third model, away from the shared peak.
    assert quote["components"]["aura"] == pytest.approx(2 if mode == "total" else 2 * 1.0375, abs=0.01)


def test_calculate_roster_unit_quote_distinguishes_aura_links_sharing_one_ability_id() -> None:
    """Regression test for a unit with several "Aura: X" choices.

    All "Aura: X" selections share one generic ``Ability`` row (slug
    "aura"), differentiated only by each link's own ``params_json`` value.
    A bare-ability-id-keyed lookup would collapse them onto one dict slot,
    so toggling one choice silently affected (or failed to affect) a
    different one — reported as "adding Aura: Furia doesn't change the cost".
    """
    aura_ability = SimpleNamespace(id=50, name="Aura: Zdolnosc", type="aura", cost_hint=None, config_json=None)
    furia_link = SimpleNamespace(ability=aura_ability, params_json='{"value": "furia|6"}', unit=None)
    zwinny_link = SimpleNamespace(ability=aura_ability, params_json='{"value": "zwinny|6"}', unit=None)
    unit = SimpleNamespace(
        quality=4,
        defense=4,
        toughness=6,
        flags="Wojownik",
        army=None,
        abilities=[furia_link, zwinny_link],
        weapon_links=[],
        default_weapon=None,
        default_weapon_id=None,
    )

    only_zwinny = costs.calculate_roster_unit_quote(
        unit, loadout={"aura": {"50:furia|6": 0, "50:zwinny|6": 1}}, count=1
    )
    only_furia = costs.calculate_roster_unit_quote(
        unit, loadout={"aura": {"50:furia|6": 1, "50:zwinny|6": 0}}, count=1
    )
    both_off = costs.calculate_roster_unit_quote(
        unit, loadout={"aura": {"50:furia|6": 0, "50:zwinny|6": 0}}, count=1
    )

    assert only_zwinny["item_costs"]["aura"]["50:furia|6"] == only_furia["item_costs"]["aura"]["50:furia|6"]
    assert only_zwinny["components"]["aura"] != only_furia["components"]["aura"]
    assert only_furia["components"]["aura"] > both_off["components"]["aura"]
    assert only_zwinny["components"]["aura"] > both_off["components"]["aura"]


@pytest.mark.parametrize("count", [0, -1, -5, "abc"])
def test_calculate_roster_unit_quote_returns_zero_contract_for_non_positive_or_unparsable_count(
    count: int | str,
) -> None:
    quote = costs.calculate_roster_unit_quote(_unit(), loadout={"mode": "TOTAL"}, count=count)

    assert quote["selected_role"] is None
    assert quote["warrior_total"] == 0.0
    assert quote["shooter_total"] == 0.0
    assert quote["selected_total"] == 0.0
    assert quote["selected_total_full"] == 0.0
    assert quote["melee_per_model"] == []
    assert quote["components"] == {
        "base": 0.0,
        "weapon": 0.0,
        "active": 0.0,
        "aura": 0.0,
        "passive": 0.0,
        "melee_crowding": 0.0,
    }
    assert quote["loadout"]["mode"] == "total"


@pytest.mark.parametrize("count", [0, -2, "oops"])
def test_roster_unit_role_totals_returns_zero_for_non_positive_or_unparsable_count(
    count: int | str,
) -> None:
    roster_unit = SimpleNamespace(unit=_unit(), count=count, extra_weapons_json=None)

    assert costs.roster_unit_role_totals(roster_unit) == {
        "wojownik": 0.0,
        "strzelec": 0.0,
    }
