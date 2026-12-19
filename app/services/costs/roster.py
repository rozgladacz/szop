"""Price roster groups and keep their cached member costs in sync."""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

from ... import models
from .passive_state import _ensure_extra_data, normalize_roster_unit_count
from .primitives import ability_identifier
from .quote import calculate_roster_unit_quote
from .role_totals import RosterGroupPrice, price_cost_group, unit_cost_models
from .unit_helpers import normalize_roster_unit_loadout


def roster_group_costs(
    roster_units: Sequence[models.RosterUnit],
    loadouts: Mapping[int, dict[str, Any] | None],
    *,
    count_overrides: Mapping[int, int] | None = None,
) -> dict[int, RosterGroupPrice]:
    """Price a group once and allocate all of its costs back to its members."""
    by_id = {ru.id: ru for ru in roster_units if ru.id is not None}
    groups: dict[int, list[int]] = {}
    for unit_id, ru in by_id.items():
        parent = getattr(ru, "parent_roster_unit_id", None)
        groups.setdefault(parent if parent in by_id else unit_id, []).append(unit_id)

    result = {}
    for anchor, member_ids in groups.items():
        ordered_ids = [anchor, *sorted(unit_id for unit_id in member_ids if unit_id != anchor)]
        anchor_loadout = loadouts.get(anchor) or {}
        role = ability_identifier(anchor_loadout.get("selected_role"))
        if role not in {"wojownik", "strzelec"}:
            classification = anchor_loadout.get("classification")
            role = ability_identifier(classification.get("slug")) if isinstance(classification, dict) else ""
        if role not in {"wojownik", "strzelec"}:
            role = "wojownik"
        model_groups = []
        for unit_id in ordered_ids:
            ru = by_id[unit_id]
            count = normalize_roster_unit_count(
                (count_overrides or {}).get(unit_id, ru.count), default=0,
            )
            raw = loadouts.get(unit_id) or {}
            normalized = normalize_roster_unit_loadout(ru.unit, raw)
            models_for_cost = raw.get("_model_loadouts")
            model_groups.append(unit_cost_models(
                ru.unit, normalized, count,
                model_loadouts=models_for_cost if isinstance(models_for_cost, list) else None,
            ))
        base_size = getattr(by_id[anchor].unit, "base_size", None)
        role, prices = price_cost_group(model_groups, base_size, fallback=role)
        warrior_total = sum(price.total("wojownik") for price in prices)
        shooter_total = sum(price.total("strzelec") for price in prices)
        for index, (unit_id, price) in enumerate(zip(ordered_ids, prices)):
            result[unit_id] = RosterGroupPrice(
                role, price, warrior_total, shooter_total, model_groups, index, base_size,
            )
    return result


def roster_unit_cost(roster_unit: models.RosterUnit) -> float:
    count = normalize_roster_unit_count(getattr(roster_unit, "count", 1), default=1)
    raw = _ensure_extra_data(getattr(roster_unit, "extra_weapons_json", None)) or {}
    model_loadouts = raw.get("_model_loadouts")
    quote = calculate_roster_unit_quote(
        getattr(roster_unit, "unit", None),
        raw,
        count,
        include_item_costs=False,
        model_loadouts=model_loadouts if isinstance(model_loadouts, list) else None,
    )
    return float(quote.get("selected_total") or 0.0)


def recalculate_roster_costs(
    roster: models.Roster | None,
    loadout_overrides: Mapping[int, dict[str, Any] | None] | None = None,
    changed_unit_ids: set[int] | None = None,
    precomputed_costs: Mapping[int, float] | None = None,
) -> tuple[float, dict[int, float]]:
    """Recalculate ``cached_cost`` for every roster unit and return total + per-unit map.

    ``loadout_overrides`` can provide transient loadouts keyed by ``RosterUnit.id``.
    Overrides are used for cost calculation in the current call and persisted back to
    ``cached_cost`` immediately.

    ``changed_unit_ids`` — when provided, refresh the affected groups and reuse
    cached values for other groups. Callers must ensure those caches are current.

    ``precomputed_costs`` — when provided, units whose id appears in this mapping
    use the given cost value directly without calling ``calculate_roster_unit_quote``.
    Callers are responsible for ensuring these values are correct (e.g. derived from
    a prior ``_classification_map`` that already computed the quote).

    Architectural rule: ORM entities and SQLAlchemy ``Session`` are processed
    sequentially in-request. If CPU parallelism is introduced in the future, it must
    run only on immutable snapshots (DTO/dict) prepared before worker execution.
    """
    if roster is None:
        return 0.0, {}
    total = 0.0
    unit_costs: dict[int, float] = {}
    roster_units = getattr(roster, "roster_units", []) or []
    pending = {
        ru.id for ru in roster_units
        if ru.id is not None and (changed_unit_ids is None or ru.id in changed_unit_ids)
        and (not precomputed_costs or ru.id not in precomputed_costs)
    }
    group_costs = {}
    if pending:
        anchors = {
            getattr(ru, "parent_roster_unit_id", None) or ru.id
            for ru in roster_units if ru.id in pending
        }
        related = [
            ru for ru in roster_units
            if (getattr(ru, "parent_roster_unit_id", None) or ru.id) in anchors
        ]
        raw_loadouts = {
            ru.id: (loadout_overrides or {}).get(ru.id)
            if (loadout_overrides or {}).get(ru.id) is not None
            else _ensure_extra_data(ru.extra_weapons_json)
            for ru in related
        }
        group_costs = roster_group_costs(related, raw_loadouts)
    for roster_unit in roster_units:
        unit_id = getattr(roster_unit, "id", None)
        grouped = group_costs.get(unit_id)
        if grouped is not None:
            cost_value = grouped.member.total(grouped.role)
        elif changed_unit_ids is not None and unit_id not in changed_unit_ids:
            cost_value = float(getattr(roster_unit, "cached_cost", None) or 0.0)
            if unit_id is not None:
                unit_costs[unit_id] = cost_value
            total += cost_value
            continue
        elif precomputed_costs and unit_id in precomputed_costs:
            cost_value = round(float(precomputed_costs[unit_id]), 2)
        else:
            cost_value = roster_unit_cost(roster_unit)
        if hasattr(roster_unit, "cached_cost"):
            roster_unit.cached_cost = cost_value
        if unit_id is not None:
            unit_costs[unit_id] = cost_value
        total += cost_value
    return round(total, 2), unit_costs


def roster_total(roster: models.Roster) -> float:
    total, _ = recalculate_roster_costs(roster)
    return total


def ensure_cached_costs(roster_units: Iterable[models.RosterUnit]) -> None:
    units = list(roster_units)
    missing_anchors = {
        ru.parent_roster_unit_id or ru.id for ru in units if ru.cached_cost is None
    }
    if missing_anchors:
        update_cached_costs(ru for ru in units if (ru.parent_roster_unit_id or ru.id) in missing_anchors)


def update_cached_costs(roster_units: Iterable[models.RosterUnit]) -> None:
    units = list(roster_units)
    loadouts = {ru.id: _ensure_extra_data(ru.extra_weapons_json) for ru in units if ru.id is not None}
    prices = roster_group_costs(units, loadouts)
    for ru in units:
        price = prices.get(ru.id)
        ru.cached_cost = price.member.total(price.role) if price is not None else roster_unit_cost(ru)


__all__ = [
    "ensure_cached_costs",
    "recalculate_roster_costs",
    "roster_total",
    "roster_unit_cost",
    "update_cached_costs",
]
