"""Refresh existing calculated prices once when a database adopts SZOP v2."""

import json
import logging
import re
from collections import Counter, defaultdict

from sqlalchemy import select, text
from sqlalchemy.orm import Session, selectinload

from ... import models
from .. import collection_match
from ._engine import COST_ENGINE_VERSION
from .budget import UnitBudgetExceeded, require_model_count
from .allocation import allocate, target_equipment
from .primitives import ability_identifier
from .unit_helpers import ability_link_loadout_key
from .passive_state import _ensure_extra_data
from .roster import recalculate_roster_costs
from .weapons import weapon_cost

logger = logging.getLogger(__name__)


TRANSPORTS = {"transport", "platforma_strzelecka", "otwarty_transport"}


def _transport_links(session):
    """Replace legacy unit flags while retaining capacities and custom labels."""
    ability = next((a for a in session.scalars(select(models.Ability).where(
        models.Ability.owner_id.is_(None), models.Ability.type == "aura"
    )) if ability_identifier(a.name) == "transport"), None)
    if ability is None:
        return {}
    result = {}
    for unit in session.scalars(select(models.Unit).where(models.Unit.flags.is_not(None))
                                .options(selectinload(models.Unit.abilities).selectinload(models.UnitAbility.ability))):
        keep = []
        for flag in unit.flags.split(","):
            slug = ability_identifier(flag)
            if slug not in TRANSPORTS:
                keep.append(flag)
                continue
            number = re.search(r"[0-9]+", flag)
            if not number:
                keep.append(flag)
                continue
            capacity = str(int(number[0]))
            default = "?" not in flag
            params = {"value": capacity, "default": default}
            names = _ensure_extra_data(unit.passive_custom_names_json) or {}
            label = names.get(flag.strip()) or names.get(f"{slug}={capacity}")
            if label:
                params["custom_name"] = label
            link = models.UnitAbility(ability=ability, params_json=json.dumps(params, ensure_ascii=False),
                                      position=len(unit.abilities))
            key = ability_link_loadout_key(link)
            if not any(ability_link_loadout_key(old) == key for old in unit.abilities):
                unit.abilities.append(link)
            result.setdefault(unit.id, []).append((slug, key, default, "!" in flag))
        if unit.id in result:
            unit.flags = ",".join(keep)
    session.flush()
    return result


def _restore_profiles(ru, loadout, rows, owned):
    """Keep old placements. A missing collection row may only consume the remainder."""
    profiles = loadout.get("_model_loadouts")
    if profiles and len(profiles) == ru.count:
        return profiles
    remaining = target_equipment(loadout, ru.count)
    profiles = []
    pending = []
    for row in rows:
        require_model_count(len(profiles) + row["qty"])
        part, qty = collection_match.compose_loadout(ru.unit, [row], {}, owned, include_model_loadouts=True)
        for i in range(row["qty"]):
            profile = part["_model_loadouts"][i] if i < qty else None
            items = target_equipment({**profile, "mode": "total"}, 1) if profile else None
            if items is None or not items <= remaining:
                pending.append(len(profiles))
                profiles.append(None)
            else:
                remaining.subtract(items)
                profiles.append(profile)
    if len(profiles) != ru.count:
        raise ValueError(f"Invalid composition for roster unit {ru.id}")
    if pending:
        replacements = []
        allocate(+remaining, len(pending), {}, Counter(), profiles=replacements)
        for index, profile in zip(pending, replacements, strict=True):
            profiles[index] = profile
    elif +remaining:
        raise ValueError(f"Missing equipment for roster unit {ru.id}")
    return profiles


def _reprice_roster(session: Session, roster: models.Roster, cache: dict, transports: dict) -> None:
    from ...routers.rosters import _roster_unit_loadout

    loadouts = {}
    reservations = defaultdict(Counter)
    # Pre-existing reservations have priority over every new allocation.
    units = sorted(roster.roster_units, key=lambda ru: (not bool(ru.composed_models_json), ru.position or 0, ru.id))
    for ru in units:
        if ru.unit is None:
            continue
        require_model_count(ru.count)
        loadout = _roster_unit_loadout(ru)
        rows = collection_match.parse_selection(ru.composed_models_json)
        profiles = None
        if rows or loadout.get("_model_loadouts"):
            owner_key = (roster.owner_id, ru.unit_id)
            if owner_key not in cache:
                cache[owner_key] = collection_match.fetch_owned_models(session, *owner_key) if roster.owner_id else []
            owned = {item.id: item for item in cache[owner_key]}
            profiles = _restore_profiles(ru, loadout, rows, owned)
        passive = loadout["passive"]
        for slug, key, default, mandatory in transports.get(ru.unit_id, ()):
            selected = default
            for old in list(passive):
                if ability_identifier(old) == slug:
                    selected = bool(passive.pop(old))
            enabled = mandatory or selected
            loadout["aura"][key] = (ru.count if loadout.get("mode") == "total" else 1) if enabled else 0
            if enabled and profiles:
                for profile in profiles:
                    profile["aura"][key] = 1
        if not ru.manual_models_json:
            ru.manual_models_json = "[]"
        if profiles:
            loadout["_model_loadouts"] = profiles
            resolved = collection_match.saved_composition(ru.unit, loadout, ru, owned.values())
            ru.composed_models_json = json.dumps(resolved, ensure_ascii=False)
        else:
            collection_match.split_classic(
                session, roster, ru, loadout, ru.count, persist=True, cache=cache, used=reservations[ru.unit_id],
            )
        for row in collection_match.parse_selection(ru.composed_models_json):
            if row.get("id") is not None:
                reservations[ru.unit_id][row["id"]] += row["qty"]
        ru.extra_weapons_json = json.dumps(loadout, ensure_ascii=False)
        loadouts[ru.id] = loadout
    recalculate_roster_costs(roster, loadout_overrides=loadouts)


def refresh_v2_prices(session: Session) -> bool:
    """Commit the marker and all supported repricing in the caller's transaction."""
    from ...routers.armies import _ability_spell_details, _weapon_spell_details
    from ...routers.rosters import _unit_eager_options

    session.execute(text(
        "CREATE TABLE IF NOT EXISTS cost_migrations (version VARCHAR(32) PRIMARY KEY)"
    ))
    marker = session.execute(text(
        "INSERT INTO cost_migrations (version) VALUES (:version)"
        " ON CONFLICT (version) DO NOTHING"
    ), {"version": COST_ENGINE_VERSION})
    if marker.rowcount != 1:
        return False

    weapons = session.scalars(select(models.Weapon)).all()
    for weapon in weapons:
        weapon.cached_cost = weapon_cost(weapon, use_cached=False)

    spells = session.scalars(select(models.ArmySpell).options(
        selectinload(models.ArmySpell.weapon), selectinload(models.ArmySpell.ability),
    )).all()
    for spell in spells:
        if spell.kind == "weapon" and spell.weapon is not None:
            spell.cost = _weapon_spell_details(spell.weapon, spell.cast_difficulty)[2]
        elif spell.kind == "ability" and spell.ability is not None:
            spell.cost = _ability_spell_details(spell.ability, spell.ability_value, spell.cast_difficulty)[2]

    transports = _transport_links(session)
    rosters = session.scalars(select(models.Roster).options(
        selectinload(models.Roster.roster_units).undefer(models.RosterUnit.manual_models_json)
        .selectinload(models.RosterUnit.unit)
        .options(*_unit_eager_options())
    )).all()
    collection_cache = {}
    skipped = 0
    for roster in rosters:
        try:
            with session.begin_nested():
                _reprice_roster(session, roster, collection_cache, transports)
        except UnitBudgetExceeded as exc:
            skipped += 1
            logger.warning("Kept previous prices for roster %s: %s", roster.id, exc)
    logger.info(
        "Refreshed SZOP v2 prices for %s weapons, %s spells and %s rosters (%s skipped)",
        len(weapons), len(spells), len(rosters) - skipped, skipped,
    )
    return True
