from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Iterable, List, Mapping

from .. import models
from ..data import abilities as ability_catalog
from . import ability_registry, costs


@dataclass
class UnitSummary:
    """Light-weight snapshot of a roster entry used for soft validation."""

    id: int | None
    parent_id: int | None
    name: str
    toughness: int
    total_cost: float
    active_count: int
    hero_models: int


def unit_is_hero(
    unit: models.Unit,
    roster_unit: models.RosterUnit | None = None,
    loadout: dict[str, Any] | None = None,
) -> bool:
    for link in _sorted_ability_links(unit):
        ability = getattr(link, "ability", None)
        if not ability:
            continue
        slug = ability_registry.ability_slug(ability)
        if not slug and ability.name:
            slug = ability_catalog.slug_for_name(ability.name)
        if slug == "bohater":
            return True
    extra = loadout
    if extra is None and roster_unit is not None:
        extra = getattr(roster_unit, "extra_weapons_json", None)
    passive_state = costs.compute_passive_state(unit, extra)
    for trait in passive_state.traits:
        if costs.ability_identifier(trait) == "bohater":
            return True
    return False


def _parse_ability_counts(
    roster_unit: models.RosterUnit,
    section: str,
    loadouts: Mapping[int, dict] | None = None,
) -> dict[int, int]:
    data: dict | None = None
    if loadouts is not None:
        roster_unit_id = getattr(roster_unit, "id", None)
        if roster_unit_id is not None:
            loadout = loadouts.get(roster_unit_id)
            if isinstance(loadout, dict):
                data = loadout
    if data is None:
        raw_payload = getattr(roster_unit, "extra_weapons_json", None)
        if not raw_payload:
            return {}
        try:
            data = json.loads(raw_payload)
        except json.JSONDecodeError:
            return {}
        if not isinstance(data, dict):
            return {}
    if not isinstance(data, dict):
        return {}
    raw_section = data.get(section)
    if isinstance(raw_section, dict):
        iterable = raw_section.items()
    elif isinstance(raw_section, list):
        iterable = []
        for entry in raw_section:
            if not isinstance(entry, dict):
                continue
            key = (
                entry.get("loadout_key")
                or entry.get("key")
                or entry.get("id")
                or entry.get("ability_id")
            )
            if key is None:
                continue
            iterable.append((key, entry.get("count") or entry.get("per_model")))
    else:
        return {}
    counts: dict[int, int] = {}
    for raw_id, raw_value in iterable:
        raw_id_str = str(raw_id)
        base_id = raw_id_str.split(":", 1)[0]
        try:
            ability_id = int(base_id)
        except (TypeError, ValueError):
            try:
                ability_id = int(float(base_id))
            except (TypeError, ValueError):
                continue
        try:
            count_value = int(raw_value)
        except (TypeError, ValueError):
            try:
                count_value = int(float(raw_value))
            except (TypeError, ValueError):
                count_value = 0
        if count_value > 0:
            counts[ability_id] = count_value
    return counts


def _active_count(
    roster_unit: models.RosterUnit, loadouts: Mapping[int, dict] | None = None
) -> int:
    counts = _parse_ability_counts(roster_unit, "active", loadouts)
    if counts:
        return sum(1 for value in counts.values() if value > 0)
    unit = getattr(roster_unit, "unit", None)
    if unit is None:
        return 0
    payload = ability_registry.unit_ability_payload(unit, "active")
    return sum(1 for entry in payload if entry.get("is_default"))


def _summaries(
    roster: models.Roster, loadouts: Mapping[int, dict[str, Any]] | None = None
) -> Iterable[UnitSummary]:
    for roster_unit in getattr(roster, "roster_units", []):
        unit = getattr(roster_unit, "unit", None)
        if unit is None:
            continue
        sanitized_loadout: dict[str, Any] | None = None
        if loadouts is not None:
            roster_unit_id = getattr(roster_unit, "id", None)
            if roster_unit_id is not None:
                mapped_loadout = loadouts.get(roster_unit_id)
                if isinstance(mapped_loadout, dict):
                    sanitized_loadout = mapped_loadout
        models_count = getattr(roster_unit, "models", None)
        if models_count is None:
            try:
                models_count = int(getattr(roster_unit, "count", 1))
            except (TypeError, ValueError):
                models_count = 1
        models_count = max(models_count, 0)
        cost_value = getattr(roster_unit, "cached_cost", None)
        if cost_value is None:
            cost_value = costs.roster_unit_cost(roster_unit)
        total_cost = float(cost_value)
        active_cnt = _active_count(roster_unit, loadouts)
        summary = UnitSummary(
            id=getattr(roster_unit, "id", None),
            parent_id=getattr(roster_unit, "parent_roster_unit_id", None),
            name=getattr(unit, "name", "Jednostka"),
            toughness=models_count * unit.toughness,
            total_cost=total_cost,
            active_count=active_cnt,
            hero_models=(
                models_count
                if unit_is_hero(unit, roster_unit, sanitized_loadout)
                else 0
            ),
        )
        yield summary


def collect_roster_warnings(
    roster: models.Roster,
    total_cost: float | None = None,
    loadouts: Mapping[int, dict] | None = None,
) -> List[str]:
    if total_cost is None:
        total_cost, _ = costs.recalculate_roster_costs(roster, loadout_overrides=loadouts)
    try:
        points_limit = float(getattr(roster, "points_limit", 0) or 0)
    except (TypeError, ValueError):
        points_limit = 0.0
    summaries = list(_summaries(roster, loadouts))
    warnings: List[str] = []
    unit_count = sum(not unit.hero_models for unit in summaries)
    if not 4 <= unit_count <= 8:
        warnings.append(f"[UNITS] Oddziałów {unit_count}, standard: 4–8.")
    hero_count = sum(unit.hero_models for unit in summaries)
    if not 1 <= hero_count <= 4:
        warnings.append(f"[HERO] Bohaterów {hero_count}, standard: 1–4.")
    if points_limit > 0 and total_cost > points_limit:
        warnings.append("[LIMIT] Przekroczony limit punktów.")

    attachments: dict[int, list[UnitSummary]] = {}
    roots: list[UnitSummary] = []
    known_ids = {summary.id for summary in summaries if summary.id is not None}
    for summary in summaries:
        if summary.parent_id in known_ids:
            attachments.setdefault(summary.parent_id, []).append(summary)
        else:
            roots.append(summary)
        if summary.active_count > 1:
            warnings.append(f"[ACTIVE] Jednostka '{summary.name}' ma więcej niż jedną zdolność aktywną.")

    group_costs = []
    for root in roots:
        members = [root, *attachments.get(root.id, ())]
        if sum(member.toughness for member in members) > 24:
            warnings.append(f"[SIZE] Oddział '{root.name}' ma więcej niż 24 Wytrzymałości.")
        group_costs.append((sum(member.total_cost for member in members), root.name))
    if group_costs:
        cheapest, cheap_name = min(group_costs)
        dearest, dear_name = max(group_costs)
        if 0 < cheapest and dearest > 4 * cheapest:
            warnings.append(f"[RATIO] Oddział '{dear_name}' jest ponad 4 razy droższy od '{cheap_name}'.")

    return warnings



def _sorted_ability_links(unit: models.Unit) -> list[models.UnitAbility]:
    links = list(getattr(unit, "abilities", []))
    links.sort(
        key=lambda link: (
            getattr(link, "position", 0),
            getattr(link, "id", 0) or 0,
        )
    )
    return links
