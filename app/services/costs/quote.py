"""Public quotes for standalone roster units and inputs for grouped quotes."""

from __future__ import annotations

from typing import Any, Sequence

from ... import models
from ..utils import ARMY_RULE_OFF_PREFIX
from ._engine import COST_ENGINE_VERSION, ROLE_SLUGS
from .budget import require_model_count
from .passive_state import _ensure_extra_data, compute_passive_state, normalize_roster_unit_count
from .primitives import _strip_role_traits, _with_role_trait, ability_identifier
from .role_totals import RosterGroupPrice, price_cost_group, unit_cost_models
from .unit_helpers import ability_cost, ability_link_loadout_key, normalize_roster_unit_loadout
from .weapons import attack_quality, weapon_cost

__all__ = ["calculate_roster_unit_quote"]


def calculate_roster_unit_quote(
    unit: models.Unit | None,
    loadout: dict[str, Any] | None = None,
    count: int = 1,
    include_item_costs: bool = True,
    *,
    melee_factors_override: Sequence[float] | None = None,
    include_model_costs: bool = False,
    model_loadouts: Sequence[dict[str, Any]] | None = None,
    group_price: RosterGroupPrice | None = None,
) -> dict[str, Any]:
    raw = _ensure_extra_data(loadout) or {}
    count = normalize_roster_unit_count(count, default=0)
    require_model_count(count)
    normalized = normalize_roster_unit_loadout(unit, raw)
    items: dict[str, dict[str, float]] = {
        "weapons": {}, "active": {}, "aura": {}, "passive_deltas": {},
    }
    result = {
        "cost_engine_version": COST_ENGINE_VERSION,
        "selected_role": None,
        "warrior_total": 0.0,
        "shooter_total": 0.0,
        "selected_total": 0.0,
        "selected_total_full": 0.0,
        "melee_per_model": [],
        "weapon_balance": {"under": False, "over": False},
        "attack_qualities": None,
        "components": {"base": 0.0, "weapon": 0.0, "active": 0.0, "aura": 0.0, "passive": 0.0, "melee_crowding": 0.0},
        "item_costs": items,
        "loadout": normalized,
    }
    if unit is None or count <= 0:
        return result

    classification = raw.get("classification")
    fallback = ability_identifier(raw.get("selected_role"))
    if fallback not in ROLE_SLUGS and isinstance(classification, dict):
        fallback = ability_identifier(classification.get("slug"))
    if fallback not in ROLE_SLUGS:
        fallback = "wojownik"

    state = compute_passive_state(unit, normalized)
    qualities = {
        "ranged": attack_quality(unit.quality, state.traits),
        "melee": attack_quality(unit.quality, state.traits, melee=True),
    }
    if group_price is None:
        rows = unit_cost_models(unit, normalized, count, passive_state=state, model_loadouts=model_loadouts)
        base_size = getattr(unit, "base_size", None)
        role, (cost,) = price_cost_group([rows], base_size, fallback=fallback, melee_factors=melee_factors_override)
        group_models = [rows]
        member_index = 0
    else:
        role, cost = group_price.role, group_price.member
        base_size = group_price.base_size
        group_models = list(group_price.models)
        member_index = group_price.member_index
        rows = group_models[member_index]
    warrior, shooter = cost.total("wojownik"), cost.total("strzelec")
    total = warrior if role == "wojownik" else shooter
    melee_weight = 2 if role == "wojownik" else 1
    savings = round(cost.melee_saving * melee_weight, 2)
    if include_model_costs:
        result["_model_costs"] = rows

    if include_item_costs:
        traits = _with_role_trait(_strip_role_traits(state.traits), role)
        morale = rows[0].morale
        weapons_by_id = {
            str(link.weapon_id): link.weapon
            for link in getattr(unit, "weapon_links", ()) or ()
            if link.weapon_id is not None and link.weapon is not None
        }
        default_id = getattr(unit, "default_weapon_id", None)
        default_weapon = getattr(unit, "default_weapon", None)
        if default_id is not None and default_weapon is not None:
            weapons_by_id.setdefault(str(default_id), default_weapon)
        items["weapons"] = {
            key: round(weapon_cost(weapon, unit.quality, traits) * morale, 2)
            for key, weapon in weapons_by_id.items()
        }
        for link in getattr(unit, "abilities", ()) or ():
            ability = getattr(link, "ability", None)
            if ability is None or ability.type not in {"active", "aura"}:
                continue
            items[ability.type][ability_link_loadout_key(link)] = round(
                ability_cost(link, traits, toughness=unit.toughness) * morale, 2
            )

        current_passive = normalized["passive"]
        for entry in state.payload:
            slug = entry.get("slug") or ""
            if not slug or slug.startswith(ARMY_RULE_OFF_PREFIX):
                continue
            identifier = ability_identifier(slug) or slug
            priced = []
            for enabled in (1, 0):
                toggled = {**normalized, "passive": {**current_passive, identifier: enabled}}
                group_models[member_index] = unit_cost_models(unit, toggled, count, model_loadouts=model_loadouts)
                changed_role, changed_costs = price_cost_group(group_models, base_size, fallback=role)
                priced.append(sum(member.total(changed_role) for member in changed_costs))
            items["passive_deltas"][identifier] = round(priced[0] - priced[1], 2)

    base = round(cost.base, 2)
    weapon = round(cost.weapon_cost(role), 2)
    active = round(cost.active, 2)
    aura = round(cost.aura, 2)
    result.update(
        selected_role=role,
        warrior_total=warrior,
        shooter_total=shooter,
        selected_total=total,
        selected_total_full=round(total + savings, 2),
        melee_per_model=[round(row.categories[1], 2) for row in rows],
        weapon_balance=cost.weapon_balance(role),
        attack_qualities=qualities,
        components={
            "base": base,
            "weapon": weapon,
            "active": active,
            "aura": aura,
            "passive": round(total - base - weapon - active - aura, 2),
            "melee_crowding": -savings,
        },
    )
    return result
