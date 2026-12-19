"""Refresh existing calculated prices once when a database adopts SZOP v2."""

import json
import logging

from sqlalchemy import select, text
from sqlalchemy.orm import Session, selectinload

from ... import models
from .. import collection_match
from ._engine import COST_ENGINE_VERSION
from .budget import UnitBudgetExceeded
from .passive_state import _ensure_extra_data
from .roster import recalculate_roster_costs
from .weapons import weapon_cost

logger = logging.getLogger(__name__)


def _reprice_roster(session: Session, roster: models.Roster, collection_cache: dict) -> None:
    from ...routers.rosters import _roster_unit_loadout

    loadouts = {}
    for ru in roster.roster_units:
        if ru.unit is None:
            continue
        raw = _ensure_extra_data(ru.extra_weapons_json)
        selection = collection_match.parse_selection(ru.composed_models_json)
        if raw is not None and selection and "_model_loadouts" not in raw:
            owner_key = (roster.owner_id, ru.unit_id)
            if roster.owner_id is not None and owner_key not in collection_cache:
                collection_cache[owner_key] = {
                    item.id: item for item in collection_match.fetch_owned_models(session, *owner_key)
                }
            try:
                composed, count = collection_match.compose_loadout(
                    ru.unit, selection, raw, collection_cache.get(owner_key, {}),
                    include_model_loadouts=True,
                )
            except UnitBudgetExceeded:
                logger.warning("Using saved aggregate loadout for roster unit %s", ru.id)
            else:
                if count == ru.count:
                    raw = {**raw, "_model_loadouts": composed["_model_loadouts"]}
                    ru.extra_weapons_json = json.dumps(raw, ensure_ascii=False)
        loadouts[ru.id] = _roster_unit_loadout(ru)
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

    rosters = session.scalars(select(models.Roster).options(
        selectinload(models.Roster.roster_units)
        .selectinload(models.RosterUnit.unit)
        .options(*_unit_eager_options())
    )).all()
    collection_cache: dict[tuple[int, int], dict[int, models.CollectionModel]] = {}
    skipped = 0
    for roster in rosters:
        try:
            with session.begin_nested():
                _reprice_roster(session, roster, collection_cache)
        except UnitBudgetExceeded as exc:
            skipped += 1
            logger.warning("Kept previous prices for roster %s: %s", roster.id, exc)
    logger.info(
        "Refreshed SZOP v2 prices for %s weapons, %s spells and %s rosters (%s skipped)",
        len(weapons), len(spells), len(rosters) - skipped, skipped,
    )
    return True
