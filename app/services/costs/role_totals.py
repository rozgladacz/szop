"""Per-model v2 cost inputs and shared oddzial pricing."""

from __future__ import annotations

from collections import Counter
from typing import Any, NamedTuple, Sequence

from ._engine import _roster_unit_classification
from .abilities import base_model_pricing
from .allocation import allocate, target_equipment
from .budget import loadout_instance_count, require_equipment_count, require_model_count
from .crowding import melee_crowding_factors
from .passive_state import _ensure_extra_data, compute_passive_state, normalize_roster_unit_count
from .primitives import _strip_role_traits, ability_identifier
from .unit_helpers import (
    _ability_link_value,
    _ability_link_is_default,
    ability_cost,
    ability_link_loadout_key,
    normalize_roster_unit_loadout,
    unit_default_weapons,
)
from .weapons import weapon_cost_components


class ModelCost(NamedTuple):
    categories: tuple[float, float, float, float, float]
    effective_toughness: float
    morale: float


class MemberCost(NamedTuple):
    base: float
    melee: float
    ranged: float
    active: float
    aura: float
    melee_saving: float
    warrior_balance: tuple[bool, bool] = (False, False)
    shooter_balance: tuple[bool, bool] = (False, False)

    def total(self, role: str) -> float:
        return round(self.base + self.active + self.aura + self.weapon_cost(role), 2)

    def weapon_cost(self, role: str) -> float:
        return self.melee + self.ranged + (self.melee if role == "wojownik" else self.ranged)

    def weapon_balance(self, role: str) -> dict[str, bool]:
        under, over = self.warrior_balance if role == "wojownik" else self.shooter_balance
        return {"under": under, "over": over}


class RosterGroupPrice(NamedTuple):
    role: str
    member: MemberCost
    warrior_group_total: float
    shooter_group_total: float
    models: Sequence[Sequence[ModelCost]]
    member_index: int
    base_size: str | None


def default_equipment(unit):
    template = Counter()
    for weapon, quantity in getattr(unit, "default_weapon_loadout", ()) or ():
        if quantity > 0:
            template["weapons", str(weapon.id)] += quantity
    for link in getattr(unit, "abilities", ()) or ():
        ability = getattr(link, "ability", None)
        if ability and ability.type in ("active", "aura") and _ability_link_is_default(link):
            template[ability.type, ability_link_loadout_key(link)] += 1
    return template


def equipment_context(unit, loadout, passive_state):
    """Use the same optional and implicit passives for proposal and quote."""
    traits = _strip_role_traits(passive_state.traits)
    known_passives = {ability_identifier(entry.get("slug")) for entry in passive_state.payload}
    ability_links = {}
    mobility = []
    for link in getattr(unit, "abilities", ()) or ():
        ability = getattr(link, "ability", None)
        if ability is None:
            continue
        name = getattr(ability, "name", "") or ""
        slug = ability_identifier(getattr(ability, "slug", None) or name)
        key = ability_link_loadout_key(link)
        if ability.type == "passive":
            if slug and slug not in known_passives:
                value = _ability_link_value(link)
                traits.append(f"{slug}({value})" if value is not None else name)
                known_passives.add(slug)
            continue
        ability_links[key] = link
        if key in loadout.get(ability.type, {}) and int(loadout[ability.type][key]) > 0:
            mobility.append(slug)

    return traits, ability_links, mobility


def equipment_prices(unit, traits, ability_links):
    """Memoize each requested item for this unit and passive selection only."""
    weapons = {
        str(link.weapon_id): link.weapon
        for link in getattr(unit, "weapon_links", ()) or ()
        if link.weapon_id is not None and getattr(link, "weapon", None) is not None
    }
    default_weapon = getattr(unit, "default_weapon", None)
    if default_weapon is not None and getattr(unit, "default_weapon_id", None) is not None:
        weapons.setdefault(str(unit.default_weapon_id), default_weapon)
    weapon_costs: dict[str, tuple[float, float]] = {}
    ability_costs: dict[str, float] = {}

    def weapon_values(key: str) -> tuple[float, float]:
        if key not in weapon_costs:
            weapon = weapons.get(key.split(":", 1)[0])
            components = weapon_cost_components(weapon, getattr(unit, "quality", 4), traits) if weapon is not None else {}
            weapon_costs[key] = (components.get("melee", 0.0), components.get("ranged", 0.0))
        return weapon_costs[key]

    def ability_value(key: str) -> float:
        if key not in ability_costs:
            link = ability_links.get(key)
            ability_costs[key] = ability_cost(link, traits, toughness=getattr(unit, "toughness", 1)) if link is not None else 0.0
        return ability_costs[key]

    return weapon_values, ability_value


def unit_cost_models(
    unit: Any,
    loadout: dict[str, Any],
    count: int,
    *,
    passive_state: Any = None,
    model_loadouts: Sequence[dict[str, Any]] | None = None,
) -> list[ModelCost]:
    """Build raw cost categories, before crowding, group bonuses and role."""
    if unit is None or count <= 0:
        return []
    require_model_count(count)
    mode_total = loadout.get("mode") == "total"
    passive_state = passive_state if passive_state is not None else compute_passive_state(unit, loadout)
    traits, ability_links, mobility = equipment_context(unit, loadout, passive_state)

    base, morale, toughness = base_model_pricing(
        unit.quality, unit.defense, unit.toughness, traits, mobility=mobility
    )
    counts = loadout["weapons"]
    active_counts = loadout["active"]
    aura_counts = loadout["aura"]
    require_equipment_count(loadout_instance_count(
        counts.values(), active_counts.values(), aura_counts.values(),
        multiplier=1 if mode_total else count,
    ))

    weapon_values, ability_value = equipment_prices(unit, traits, ability_links)

    def equipment_value(items: dict[str, int]) -> tuple[float, float]:
        melee = ranged = 0.0
        for key, quantity in items.items():
            melee_price, ranged_price = weapon_values(key)
            melee += melee_price * quantity
            ranged += ranged_price * quantity
        return melee, ranged

    # An explicitly composed empty loadout remains empty. A regular unit
    # without a weapon selection receives its default armament per model.
    composed = model_loadouts is not None and len(model_loadouts) == count
    if composed:
        for section in ("weapons", "active", "aura"):
            aggregate: Counter[str] = Counter()
            for model in model_loadouts:
                if not isinstance(model, dict) or not isinstance(model.get(section), dict):
                    composed = False
                    break
                quantities = model[section]
                if any(type(value) is not int or value < 0 for value in quantities.values()):
                    composed = False
                    break
                aggregate.update(quantities)
            factor = 1 if mode_total else count
            if not composed or aggregate != Counter({k: n * factor for k, n in loadout[section].items()}):
                composed = False
                break
    defaults = unit_default_weapons(unit) if not counts and not composed else []
    if defaults:
        require_equipment_count((len(defaults) * count) + loadout_instance_count(
            (), active_counts.values(), aura_counts.values(), multiplier=1 if mode_total else count,
        ))
    if mode_total and not composed:
        target = target_equipment(loadout, count)
        if defaults:
            for weapon in defaults:
                target["weapons", str(weapon.id)] += count
        prices = {}
        for section, key in target:
            prices[section, key] = (*weapon_values(key), 0) if section == "weapons" else (0, 0, ability_value(key))
        template = default_equipment(unit)
        profiles = []
        allocate(target, count, prices, template, profiles=profiles)
        model_loadouts = profiles
        composed = True

    if composed:
        rows = []
        for model in model_loadouts:
            melee, ranged = equipment_value(model.get("weapons", {}))
            active = sum(ability_value(k) * n for k, n in model.get("active", {}).items())
            aura = sum(ability_value(k) * n for k, n in model.get("aura", {}).items())
            rows.append(ModelCost((base, melee, ranged, active, aura), toughness, morale))
        return rows

    default_melee = default_ranged = 0.0
    for weapon in defaults:
        components = weapon_cost_components(weapon, unit.quality, traits)
        default_melee += components["melee"]
        default_ranged += components["ranged"]

    if "masywny" not in traits:
        melee, ranged = equipment_value(counts)
        active = sum(ability_value(k) * n for k, n in active_counts.items())
        aura = sum(ability_value(k) * n for k, n in aura_counts.items())
        return [ModelCost((base, melee + default_melee, ranged + default_ranged, active, aura), toughness, morale)] * count

    rows = [[base, default_melee, default_ranged, 0.0, 0.0] for _ in range(count)]
    melee, ranged = equipment_value(counts)
    for row in rows:
        row[1] += melee
        row[2] += ranged

    for column, items in ((3, active_counts), (4, aura_counts)):
        instances = sorted(
            (ability_value(key) for key, quantity in items.items() for _ in range(quantity)),
            reverse=True,
        )
        for index, cost in enumerate(instances):
            rows[index % count][column] += cost
    return [ModelCost(tuple(row), toughness, morale) for row in rows]


def price_cost_group(
    groups: Sequence[Sequence[ModelCost]],
    base_size: str | None,
    *,
    fallback: str = "wojownik",
    melee_factors: Sequence[float] | None = None,
) -> tuple[str, list[MemberCost]]:
    """Apply one group premium and one set of bases before choosing the role."""
    models = [model for group in groups for model in group]
    if not models:
        return fallback, [MemberCost(0, 0, 0, 0, 0, 0) for _ in groups]
    premium = sum(model.effective_toughness for model in models) / 100
    highest = [
        max(range(len(models)), key=lambda index: models[index].categories[column])
        for column in range(3)
    ]
    # Retain separate item subtotals but award both to the same carrier.
    special_peak = max(range(len(models)), key=lambda i: sum(models[i].categories[3:]))
    highest.extend((special_peak, special_peak))
    if melee_factors is None:
        melee_factors = melee_crowding_factors(
            [model.categories[1] for model in models], base_size
        )
    members = []
    melee_total = ranged_total = 0.0
    index = 0
    for group in groups:
        totals = [0.0] * 5
        melee_saving = 0.0
        warrior_under = warrior_over = shooter_under = shooter_over = False
        for model in group:
            adjusted = [
                cost + (cost * premium if highest[column] == index else 0.0)
                for column, cost in enumerate(model.categories)
            ]
            full_melee = adjusted[1]
            adjusted[1] *= melee_factors[index]
            melee_total += adjusted[1]
            ranged_total += adjusted[2]
            melee_saving += (full_melee - adjusted[1]) * model.morale
            melee, ranged = adjusted[1] * model.morale, adjusted[2] * model.morale
            lower = 5 * model.effective_toughness
            upper = 25 * model.effective_toughness
            warrior_weapon, shooter_weapon = 2 * melee + ranged, melee + 2 * ranged
            warrior_under |= warrior_weapon < lower
            warrior_over |= warrior_weapon > upper
            shooter_under |= shooter_weapon < lower
            shooter_over |= shooter_weapon > upper
            for column, cost in enumerate(adjusted):
                totals[column] += cost * model.morale
            index += 1
        members.append(MemberCost(
            *totals, melee_saving, (warrior_under, warrior_over), (shooter_under, shooter_over),
        ))
    return _roster_unit_classification(melee_total, ranged_total, fallback=fallback), members


def roster_unit_role_totals(
    roster_unit: Any,
    payload: dict[str, Any] | None = None,
    *,
    _passive_state: Any = None,
    melee_factors: Sequence[float] | None = None,
) -> dict[str, float]:
    unit = getattr(roster_unit, "unit", None)
    count = normalize_roster_unit_count(getattr(roster_unit, "count", 0), default=0)
    if unit is None or count <= 0:
        return {"wojownik": 0.0, "strzelec": 0.0}
    raw = payload if isinstance(payload, dict) else _ensure_extra_data(getattr(roster_unit, "extra_weapons_json", None))
    normalized = normalize_roster_unit_loadout(unit, raw)
    profiles = raw.get("_model_loadouts") if isinstance(raw, dict) else None
    rows = unit_cost_models(
        unit, normalized, count, passive_state=_passive_state,
        model_loadouts=profiles if isinstance(profiles, list) else None,
    )
    _, (cost,) = price_cost_group([rows], getattr(unit, "base_size", None), melee_factors=melee_factors)
    return {role: cost.total(role) for role in ("wojownik", "strzelec")}
