from __future__ import annotations

import json
import math
from types import SimpleNamespace

from fastapi import APIRouter, Body, Depends, Form, HTTPException, Request

from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from ..templating import Jinja2Templates
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session, selectinload

from .. import models
from ..data import abilities as ability_catalog
from ..db import get_db
from ..paths import TEMPLATES_DIR
from ..security import get_current_user
from ..services import ability_registry, army_rules as army_rule_service, costs, utils
from ..services.costs.budget import require_equipment_count, require_model_count, require_option_count
from ..services.costs.unit_helpers import _ability_link_is_default

MAX_ARMY_SPELLS = 6
FORBIDDEN_SPELL_SLUGS = {"mag", "przekaznik"}
FORBIDDEN_SPELL_WEAPON_TRAITS = {
    "impet",
    "zuzywalny",
    "niezawodny",
    "szturmowa",
    "rozrywajacy",
    "nieporeczny",
    "burzaca",
    "unik",
    "podkrecenie",
    "atak_wrecz",
}

SPELL_WEAPON_DEFINITIONS = [
    definition
    for definition in ability_catalog.definitions_by_type("weapon")
    if definition.slug not in FORBIDDEN_SPELL_WEAPON_TRAITS
]
SPELL_WEAPON_DEFINITION_MAP = {
    definition.slug: definition for definition in SPELL_WEAPON_DEFINITIONS
}
SPELL_WEAPON_DEFINITION_PAYLOAD = [
    ability_catalog.to_dict(definition)
    for definition in SPELL_WEAPON_DEFINITIONS
]
SPELL_WEAPON_SYNONYMS = {
    "deadly": "zabojczy",
    "blast": "rozprysk",
    "indirect": "niebezposredni",
    "impact": "impet",
    "lock on": "namierzanie",
    "limited": "zuzywalny",
    "reliable": "niezawodny",
    "rending": "rozrywajacy",
    "precise": "precyzyjny",
    "penetrating": "przebijajaca",
    "corrosive": "zracy",
    "assault": "szturmowa",
    "brutal": "brutalny",
    "brutalny": "brutalny",
    "brutalna": "brutalny",
    "bez regeneracji": "brutalny",
    "bez regegenracji": "brutalny",
    "no regen": "brutalny",
    "no regeneration": "brutalny",
    "overcharge": "podkrecenie",
    "overclock": "podkrecenie",
}

SPELL_RANGE_OPTIONS = []
for value in sorted(costs.RANGE_TABLE.keys()):
    label = "Wręcz" if value == 0 else f"{value}\""
    SPELL_RANGE_OPTIONS.append({"value": str(value), "label": label})

router = APIRouter(prefix="/armies", tags=["armies"])
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


def _normalized_trait_identifier(slug: str | None) -> str | None:
    if slug is None:
        return None
    identifier = costs.ability_identifier(slug)
    if identifier:
        return identifier
    text = str(slug).strip()
    if not text:
        return None
    return text.casefold()


def _is_hidden_trait(slug: str | None) -> bool:
    normalized = _normalized_trait_identifier(slug)
    return bool(normalized and normalized in utils.HIDDEN_TRAIT_SLUGS)


def _parse_bool(value: str | None) -> bool:
    if value is None:
        return False
    return value.lower() in {"1", "true", "on", "yes"}


def _base_passive_definitions() -> list[dict]:
    # Weapon choices for Mistrzostwo — built once at startup from in-memory catalog.
    mistrzostwo_choices = [
        {"value": w.slug, "label": w.name, "description": w.description}
        for w in ability_catalog.definitions_by_type("weapon")
        if w.slug not in ability_registry.EXCLUDED_MISTRZOSTWO_WEAPON_SLUGS
    ]
    entries: list[dict] = []
    for definition in ability_catalog.definitions_by_type("passive"):
        if definition.blocked:
            continue
        entry = ability_catalog.to_dict(definition)
        if _is_hidden_trait(entry.get("slug")):
            continue
        if definition.slug == "mistrzostwo":
            entry["value_choices"] = mistrzostwo_choices
            entry["value_kind"] = "weapon"
        entries.append(entry)
    return sorted(entries, key=lambda e: e.get("display_name", "").casefold())


_BASE_PASSIVE_DEFINITIONS = _base_passive_definitions()


def passive_definitions_for_army(army: models.Army | None) -> list[dict]:
    definitions = [dict(entry) for entry in _BASE_PASSIVE_DEFINITIONS]
    if army is None:
        return definitions
    seen_slugs = {
        entry.get("slug")
        for entry in definitions
        if isinstance(entry.get("slug"), str) and entry.get("slug")
    }
    dynamic_entries: list[dict] = []
    for rule in army_rule_service.parse_rules(army.passive_rules):
        rule_slug = str(rule.get("slug") or "").strip()
        if not rule_slug:
            continue
        disabled_slug = f"{utils.ARMY_RULE_OFF_PREFIX}{rule_slug}"
        if disabled_slug in seen_slugs:
            continue
        label_hint = rule.get("label") or rule.get("base_label") or rule_slug
        _, display_label, description = utils.army_rule_disabled_texts(
            disabled_slug,
            label_hint,
        )
        dynamic_entries.append(
            {
                "slug": disabled_slug,
                "name": display_label,
                "display_name": display_label,
                "description": description,
                "requires_value": False,
                "value_type": None,
                "value_choices": [],
            }
        )
        seen_slugs.add(disabled_slug)
    if dynamic_entries:
        dynamic_entries.sort(
            key=lambda entry: entry.get("display_name", "").casefold()
        )
        definitions.extend(dynamic_entries)
    return definitions


def _ensure_army_view_access(army: models.Army, user: models.User) -> None:
    if user.is_admin:
        return
    if army.owner_id not in (None, user.id):
        raise HTTPException(status_code=403, detail="Brak dostępu do armii")


def _army_can_edit(army: models.Army, user: models.User) -> bool:
    return user.is_admin or army.owner_id == user.id


def _ensure_army_edit_access(army: models.Army, user: models.User) -> None:
    if not _army_can_edit(army, user):
        raise HTTPException(status_code=403, detail="Brak dostępu do armii")


def _ordered_army_units(db: Session, army: models.Army) -> list[models.Unit]:
    return (
        db.execute(
            select(models.Unit)
            .where(models.Unit.army_id == army.id)
            .order_by(models.Unit.position, models.Unit.id)
        )
        .scalars()
        .all()
    )


def _clone_army_contents(
    db: Session,
    source: models.Army,
    target: models.Army,
    *,
    link_parent_units: bool,
) -> None:
    unit_owner_id = target.owner_id
    source_units = sorted(
        list(getattr(source, "units", []) or []),
        key=lambda item: (
            (getattr(item, "position", 0) or 0),
            getattr(item, "id", 0) or 0,
        ),
    )
    for unit in source_units:
        cloned_unit = models.Unit(
            army=target,
            owner_id=unit_owner_id,
            name=unit.name,
            quality=unit.quality,
            defense=unit.defense,
            toughness=unit.toughness,
            flags=unit.flags,
            default_weapon_id=unit.default_weapon_id,
            position=unit.position,
            typical_models=unit.typical_model_count,
        )
        if link_parent_units:
            cloned_unit.parent = unit
        db.add(cloned_unit)

        for ability_link in getattr(unit, "abilities", []) or []:
            db.add(
                models.UnitAbility(
                    unit=cloned_unit,
                    ability_id=ability_link.ability_id,
                    params_json=ability_link.params_json,
                )
            )

        for weapon_link in getattr(unit, "weapon_links", []) or []:
            count_raw = getattr(weapon_link, "default_count", None)
            is_default = bool(getattr(weapon_link, "is_default", False))
            try:
                default_count = int(count_raw)
            except (TypeError, ValueError):
                default_count = 1 if is_default else 0
            if default_count < 0:
                default_count = 0
            if not is_default and default_count > 0:
                is_default = True

            db.add(
                models.UnitWeapon(
                    unit=cloned_unit,
                    weapon_id=weapon_link.weapon_id,
                    is_default=is_default,
                    default_count=default_count,
                    position=getattr(weapon_link, "position", 0) or 0,
                )
            )

    spell_weapon_map: dict[int, models.Weapon] = {}
    for spell in list(getattr(source, "spells", []) or []):
        new_weapon: models.Weapon | None = None
        weapon_id = spell.weapon_id
        if spell.kind == "weapon" and spell.weapon_id:
            source_weapon = spell.weapon
            if source_weapon and source_weapon.army_id == source.id:
                new_weapon = spell_weapon_map.get(source_weapon.id)
                if new_weapon is None:
                    new_weapon = models.Weapon(
                        armory=target.armory,
                        army=target,
                        owner_id=target.owner_id,
                        name=source_weapon.name,
                        range=source_weapon.range,
                        attacks=source_weapon.attacks,
                        ap=source_weapon.ap,
                        tags=source_weapon.tags,
                        notes=source_weapon.notes,
                    )
                    new_weapon.cached_cost = source_weapon.cached_cost
                    db.add(new_weapon)
                    spell_weapon_map[source_weapon.id] = new_weapon
                weapon_id = None
        db.add(
            models.ArmySpell(
                army=target,
                kind=spell.kind,
                ability_id=spell.ability_id,
                ability_value=spell.ability_value,
                weapon=new_weapon,
                weapon_id=weapon_id,
                base_label=spell.base_label,
                description=spell.description,
                cost=spell.cost,
                position=spell.position,
                custom_name=spell.custom_name,
            )
        )


def _resequence_army_units(units: list[models.Unit]) -> None:
    for index, unit in enumerate(units):
        unit.position = index


def _move_unit_in_sequence(
    units: list[models.Unit],
    unit_id: int,
    direction: str,
) -> bool:
    """Move a unit within an ordered sequence.

    The ``units`` collection is mutated in place and should already be ordered
    by ``(position, id)``. Returns ``True`` when the unit order changed.
    """

    try:
        index = next(i for i, item in enumerate(units) if item.id == unit_id)
    except StopIteration:
        return False

    if direction == "up":
        if index == 0:
            return False
        units[index - 1], units[index] = units[index], units[index - 1]
        return True

    if direction == "down":
        if index >= len(units) - 1:
            return False
        units[index + 1], units[index] = units[index], units[index + 1]
        return True

    return False


def _group_units_by_group(
    groups: list[models.UnitGroup],
    units: list[models.Unit],
) -> list[tuple[models.UnitGroup | None, list[models.Unit]]]:
    """Return [(group or None, units)] ordered by group position then unit position.

    Empty groups are included. Units whose ``group_id`` does not match any existing
    group (dangling reference) are treated as ungrouped.
    """

    ordered_groups = sorted(groups, key=lambda g: (g.position, g.id))
    valid_ids = {g.id for g in ordered_groups}
    buckets: dict[int | None, list[models.Unit]] = {g.id: [] for g in ordered_groups}
    buckets[None] = []
    for unit in sorted(units, key=lambda u: (u.position, u.id)):
        key = unit.group_id if unit.group_id in valid_ids else None
        buckets[key].append(unit)

    result: list[tuple[models.UnitGroup | None, list[models.Unit]]] = [
        (group, buckets[group.id]) for group in ordered_groups
    ]
    if buckets[None] or not ordered_groups:
        result.append((None, buckets[None]))
    return result


def _get_default_ruleset(db: Session) -> models.RuleSet | None:
    return (
        db.execute(select(models.RuleSet).order_by(models.RuleSet.id))
        .scalars()
        .first()
    )


def _available_armories(db: Session, user: models.User) -> list[models.Armory]:
    query = (
        select(models.Armory)
        .options(selectinload(models.Armory.parent))
        .order_by(models.Armory.name)
    )
    if not user.is_admin:
        query = query.where(
            or_(
                models.Armory.owner_id == user.id,
                models.Armory.owner_id.is_(None),
            )
        )
    return db.execute(query).scalars().all()


def _ensure_armory_access(armory: models.Armory, user: models.User) -> None:
    if user.is_admin:
        return
    if armory.owner_id not in (None, user.id):
        raise HTTPException(status_code=403, detail="Brak dostępu do zbrojowni")


def _load_army_detail(db: Session, army_id: int) -> models.Army | None:
    return (
        db.execute(
            select(models.Army)
            .options(
                selectinload(models.Army.armory),
                selectinload(models.Army.units).options(
                    selectinload(models.Unit.weapon_links).selectinload(
                        models.UnitWeapon.weapon
                    ),
                    selectinload(models.Unit.default_weapon),
                    selectinload(models.Unit.abilities).selectinload(
                        models.UnitAbility.ability
                    ),
                ),
                selectinload(models.Army.weapons),
                selectinload(models.Army.spells).selectinload(models.ArmySpell.weapon),
                selectinload(models.Army.unit_groups),
            )
            .where(models.Army.id == army_id)
        )
        .scalars()
        .first()
    )


def _normalized_weapon_name(value: str | None) -> str:
    if not value:
        return ""
    return value.strip().casefold()


def _armory_weapons(db: Session, armory: models.Armory) -> utils.ArmoryWeaponCollection:
    return utils.load_armory_weapons(db, armory)


def _weapon_tree_payload(weapons: list[models.Weapon]) -> dict[str, object]:
    if not weapons:
        return {"tree": [], "flat": []}

    nodes: dict[int, dict[str, object]] = {}
    for weapon in weapons:
        range_value = costs.normalize_range_value(weapon.effective_range)
        category = "ranged" if range_value > 0 else "melee"
        nodes[weapon.id] = {
            "id": weapon.id,
            "name": weapon.effective_name,
            "parent_id": weapon.parent_id,
            "children": [],
            "depth": 0,
            "path": [],
            "path_labels": [],
            "path_text": "",
            "range_value": range_value,
            "category": category,
            "attacks": weapon.display_attacks,
            "ap": weapon.effective_ap,
            "abilities": [{"raw": t} for t in costs.split_traits(weapon.effective_tags)],
            "cost": float(weapon.effective_cached_cost) if weapon.effective_cached_cost is not None else costs.weapon_cost(weapon),
            "is_leaf": True,
        }

    source_node_map: dict[int, dict[str, object]] = {}
    for weapon in weapons:
        node = nodes.get(weapon.id)
        if not node:
            continue
        parent = weapon.parent
        if (
            parent
            and parent.id is not None
            and getattr(parent, "armory_id", None) != weapon.armory_id
        ):
            visited_sources: set[int] = set()
            current = parent
            while current is not None:
                source_id = getattr(current, "id", None)
                if source_id is None or source_id in visited_sources:
                    break
                visited_sources.add(source_id)
                source_node_map.setdefault(source_id, node)
                current = getattr(current, "parent", None)

    roots: list[dict[str, object]] = []
    for weapon in weapons:
        node = nodes[weapon.id]
        parent_id = weapon.parent_id
        parent_node: dict[str, object] | None = None
        if parent_id is not None and parent_id in nodes:
            parent_node = nodes[parent_id]
        else:
            local_parent: dict[str, object] | None = None
            parent = weapon.parent
            if parent_id and parent is not None:
                visited_sources: set[int] = set()
                current = parent
                while current is not None:
                    source_id = getattr(current, "id", None)
                    if source_id is None or source_id in visited_sources:
                        break
                    visited_sources.add(source_id)
                    candidate = source_node_map.get(source_id)
                    if candidate and candidate is not node:
                        local_parent = candidate
                        break
                    current = getattr(current, "parent", None)
            if local_parent is not None:
                parent_node = local_parent
                parent_id_value = parent_node.get("id")
                try:
                    parent_id = int(parent_id_value) if parent_id_value is not None else None
                except (TypeError, ValueError):
                    parent_id = None
            else:
                parent_id = None

        node["parent_id"] = parent_id
        if parent_node is not None:
            parent_node.setdefault("children", []).append(node)
        else:
            roots.append(node)

    def sort_children(node: dict[str, object]) -> None:
        children = node.get("children", []) or []
        children.sort(key=lambda item: str(item.get("name", "")).casefold())
        for child in children:
            sort_children(child)

    for root in roots:
        sort_children(root)

    flat: list[dict[str, object]] = []
    visited: set[int] = set()

    def assign(node: dict[str, object], depth: int, path_ids: list[int], path_labels: list[str]) -> None:
        node_id = int(node.get("id", 0) or 0)
        if node_id in visited:
            return
        visited.add(node_id)

        name = str(node.get("name", "")).strip() or f"Broń #{node_id}"
        current_path_ids = [*path_ids, node_id]
        current_path_labels = [*path_labels, name]

        node["depth"] = depth
        node["path"] = current_path_ids
        node["path_labels"] = current_path_labels
        node["path_text"] = " / ".join(current_path_labels)

        children = node.get("children", []) or []
        for child in children:
            assign(child, depth + 1, current_path_ids, current_path_labels)

        is_leaf = not bool(children)
        node["is_leaf"] = is_leaf
        flat.append(
            {
                "id": node_id,
                "name": name,
                "parent_id": node.get("parent_id"),
                "depth": depth,
                "path": current_path_ids,
                "path_labels": current_path_labels,
                "path_text": node["path_text"],
                "range_value": node.get("range_value", 0),
                "category": node.get("category"),
                "attacks": node.get("attacks"),
                "ap": node.get("ap"),
                "abilities": node.get("abilities", []),
                "cost": node.get("cost", 0.0),
                "is_leaf": is_leaf,
            }
        )

    roots.sort(key=lambda item: str(item.get("name", "")).casefold())
    for root in roots:
        assign(root, 0, [], [])

    return {"tree": roots, "flat": flat}


def _ordered_weapons(db: Session, armory: models.Armory, weapon_ids: list[int]) -> list[models.Weapon]:
    if not weapon_ids:
        return []
    utils.ensure_armory_variant_sync(db, armory)
    query = select(models.Weapon).where(
        models.Weapon.armory_id == armory.id,
        models.Weapon.id.in_(weapon_ids),
    )
    weapons = db.execute(query).scalars().all()
    weapon_map = {weapon.id: weapon for weapon in weapons}
    missing_ids = {weapon_id for weapon_id in weapon_ids if weapon_id not in weapon_map}
    if missing_ids:
        raise HTTPException(status_code=404)
    ordered: list[models.Weapon] = []
    seen: set[int] = set()
    for weapon_id in weapon_ids:
        if weapon_id in weapon_map and weapon_id not in seen:
            ordered.append(weapon_map[weapon_id])
            seen.add(weapon_id)
    return ordered


def _normalized_custom_name(value: str | None) -> str:
    if not value:
        return ""
    return value.strip()[: models.ARMY_SPELL_NAME_MAX_LENGTH]


def _next_spell_position(army: models.Army) -> int:
    max_position = 0
    for spell in getattr(army, "spells", []) or []:
        try:
            position = int(getattr(spell, "position", 0) or 0)
        except (TypeError, ValueError):
            position = 0
        if position > max_position:
            max_position = position
    return max_position + 1


def _resequence_spells(army: models.Army) -> None:
    spells = list(getattr(army, "spells", []) or [])
    if not spells:
        return
    for index, spell in enumerate(
        sorted(spells, key=lambda item: ((getattr(item, "position", 0) or 0), getattr(item, "id", 0) or 0)),
        start=1,
    ):
        if spell.position != index:
            spell.position = index


def _format_weapon_trait(trait: str) -> str:
    text = (trait or "").strip()
    if not text:
        return ""
    parts = text.split()
    if len(parts) == 2 and parts[1].isdigit():
        return f"{parts[0].casefold()}({parts[1]})"
    return text.casefold()


def _weapon_spell_base_details(weapon: models.Weapon) -> tuple[str, str]:
    attacks = getattr(weapon, "display_attacks", None)
    if attacks is None:
        attacks = weapon.effective_attacks
        try:
            attacks = int(math.floor(float(attacks)))
        except (TypeError, ValueError):
            attacks = 1
    attacks = int(attacks or 0)
    attack_label = "trafienie" if attacks == 1 else f"{attacks} trafienia"
    range_raw = (weapon.effective_range or "").strip()
    range_label = f"{range_raw}\"" if range_raw else "Wręcz"
    strength = int(getattr(weapon, "effective_ap", 0) or 0)
    base_label = f"{attack_label} {range_label} S{strength}"
    traits = [
        _format_weapon_trait(trait)
        for trait in costs.split_traits(getattr(weapon, "effective_tags", None))
    ]
    traits = [trait for trait in traits if trait]
    if traits:
        base_label = f"{base_label} {', '.join(traits)}"

    description_parts: list[str] = []
    name = (weapon.effective_name or "").strip()
    if name:
        description_parts.append(name)
    description_parts.append(f"Zasięg: {range_label}")
    description_parts.append(f"Ataki: {attacks}")
    description_parts.append(f"Siła: {strength}")
    if traits:
        description_parts.append(f"Cechy: {', '.join(traits)}")
    notes = (weapon.effective_notes or "").strip()
    if notes:
        description_parts.append(notes)
    description = " | ".join(part for part in description_parts if part)
    return base_label.strip(), description.strip()


def _weapon_spell_details(
    weapon: models.Weapon, difficulty: int = costs.SPELL_DIFFICULTY_DEFAULT
) -> tuple[str, str, int]:
    base_label, description = _weapon_spell_base_details(weapon)
    # use_cached=False: the spell cost must scale with the chosen difficulty,
    # never return the weapon's armory cache (only valid for quality 4).
    cost_value = costs.weapon_cost(
        weapon,
        unit_quality=costs.clamp_spell_difficulty(difficulty),
        use_cached=False,
    )
    cost = costs.spell_weapon_token_cost(cost_value)
    return base_label, description, cost


def _ability_spell_point_cost(ability: models.Ability, value: str | None) -> float:
    if ability.cost_hint is not None and not costs.ability_uses_order_like_cost(ability):
        return float(ability.cost_hint)
    return costs.ability_cost_from_name(ability.name or "", value)


def _ability_spell_details(
    ability: models.Ability,
    value: str | None,
    difficulty: int = costs.SPELL_DIFFICULTY_DEFAULT,
) -> tuple[str, str, int]:
    slug = ability_registry.ability_slug(ability)
    definition = ability_catalog.find_definition(slug) if slug else None
    base_label = ""
    if definition:
        base_label = ability_catalog.display_with_value(definition, value)
    if not base_label:
        base_label = ability.name or slug or ""
    description = ability_catalog.combined_description(
        definition,
        value,
        ability.description if ability else None,
    )
    base_cost = _ability_spell_point_cost(ability, value)
    cost = costs.spell_ability_token_cost(base_cost, difficulty)
    return base_label.strip(), description, cost


def _spell_page_context(
    request: Request,
    army: models.Army,
    current_user: models.User,
    db: Session,
    *,
    error: str | None = None,
    info: str | None = None,
    editing_spell: models.ArmySpell | None = None,
) -> dict:
    spells = list(getattr(army, "spells", []) or [])
    spells.sort(key=lambda item: ((getattr(item, "position", 0) or 0), getattr(item, "id", 0) or 0))
    for spell in spells:
        if getattr(spell, "kind", "") != "weapon" or not getattr(spell, "weapon", None):
            continue
        difficulty = costs.clamp_spell_difficulty(spell.cast_difficulty)
        base_label, description, cost = _weapon_spell_details(spell.weapon, difficulty)
        spell.base_label = base_label
        spell.description = description
        spell.cost = cost
    can_edit = _army_can_edit(army, current_user)
    ability_options: list[dict] = []
    passive_definitions: list = []
    if can_edit:
        # Only the "Dodaj/Edytuj moc" form (edit-only) reads these; skip the
        # ability-catalog sync + scan entirely for view-only requests.
        ability_options = [
            entry
            for entry in ability_registry.definition_payload(db, "active")
            if entry.get("ability_id") and entry.get("slug") not in FORBIDDEN_SPELL_SLUGS
        ]
        ability_options.sort(key=lambda entry: (entry.get("display_name") or entry.get("name") or "").casefold())
        passive_definitions = passive_definitions_for_army(army)
    remaining_slots = max(0, MAX_ARMY_SPELLS - len(spells))
    return {
        "request": request,
        "user": current_user,
        "army": army,
        "can_edit": can_edit,
        "spells": spells,
        "ability_options": ability_options,
        "remaining_slots": remaining_slots,
        "name_max_length": models.ARMY_SPELL_NAME_MAX_LENGTH,
        "passive_definitions": passive_definitions,
        "spell_difficulties": list(range(costs.SPELL_DIFFICULTY_MIN, costs.SPELL_DIFFICULTY_MAX + 1)),
        "spell_difficulty_default": costs.SPELL_DIFFICULTY_DEFAULT,
        "editing_spell": editing_spell,
        "error": error,
        "info": info,
    }


def _passive_payload(unit: models.Unit | None) -> list[dict]:
    flags = unit.flags if unit else None
    payload = utils.passive_flags_to_payload(flags)
    quality = getattr(unit, "quality", 4) or 4
    defense = getattr(unit, "defense", 4) or 4
    toughness = getattr(unit, "toughness", 1) or 1
    default_weapons = unit.default_weapons if unit else []
    custom_names = ability_registry.passive_custom_names(unit)
    result: list[dict] = []
    for item in payload:
        if not item:
            continue
        if _is_hidden_trait(item.get("slug")):
            continue
        item = dict(item)
        name = item.get("label") or item.get("slug") or ""
        value = item.get("value")
        item["cost"] = costs.ability_cost_from_name(
            name, value, quality=quality, defense=defense, toughness=toughness,
            weapons=default_weapons,
        )
        slug = str(item.get("slug") or "").strip()
        val_str = str(value or "").strip()
        key = f"{slug}={val_str}" if val_str else slug
        cn = custom_names.get(key)
        if cn:
            item["custom_name"] = cn
        result.append(item)
    return result


def _parse_selection_payload(text: str | None) -> list[dict]:
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    parsed: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        slug_text = str(item.get("slug") or "").strip()
        if not slug_text:
            continue
        entry = dict(item)
        entry["slug"] = slug_text
        if slug_text.startswith(utils.ARMY_RULE_OFF_PREFIX):
            label_hint = (
                entry.get("value")
                or entry.get("label")
                or entry.get("base_label")
                or entry.get("raw")
            )
            base_label, _, _ = utils.army_rule_disabled_texts(
                slug_text,
                label_hint,
            )
            entry["value"] = base_label
        parsed.append(entry)
    return parsed


def _spell_parse_optional_float(value: str | None) -> float | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return float(text.replace(",", "."))
    except ValueError as exc:  # pragma: no cover - validation branch
        raise ValueError("Nieprawidłowa wartość liczby ataków") from exc


def _spell_parse_optional_int(value: str | None) -> int | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError as exc:  # pragma: no cover - validation branch
        raise ValueError("Nieprawidłowa wartość Siły") from exc


def _spell_trait_base_and_value(trait: str) -> tuple[str, str]:
    normalized = costs.normalize_name(trait)
    number = costs.extract_number(normalized)
    value = ""
    base = normalized.strip()
    if number:
        if abs(number - int(number)) < 1e-6:
            number_text = str(int(number))
        else:
            number_text = str(number)
        if "(" in normalized and normalized.endswith(")"):
            base = normalized.split("(", 1)[0].strip()
        else:
            base = normalized.split(number_text, 1)[0].strip()
        value = number_text
    return base, value


def _spell_weapon_tags_payload(tags_text: str | None) -> list[dict]:
    payload: list[dict] = []
    if not tags_text:
        return payload
    traits = costs.split_traits(tags_text)
    for trait in traits:
        base, value = _spell_trait_base_and_value(trait)
        slug = SPELL_WEAPON_SYNONYMS.get(base, base.replace(" ", "_"))
        if slug in FORBIDDEN_SPELL_WEAPON_TRAITS:
            continue
        definition = SPELL_WEAPON_DEFINITION_MAP.get(slug)
        value_text = value
        if definition and not definition.value_label:
            value_text = ""
        label = (
            ability_catalog.display_with_value(definition, value_text)
            if definition
            else trait.strip()
        )
        description = ""
        if definition:
            description = ability_catalog.description_with_value(
                definition, value_text
            )
        if not description:
            description = trait.strip()
        payload.append(
            {
                "slug": definition.slug if definition else "__custom__",
                "value": value_text,
                "label": label,
                "raw": trait.strip(),
                "description": description,
            }
        )
    return payload


def _spell_normalized_trait_slug(item: dict) -> str | None:
    slug = (item.get("slug") or "").strip().casefold()
    if slug and slug != "__custom__":
        return slug
    raw = (item.get("raw") or "").strip()
    if not raw:
        raw = (item.get("label") or "").strip()
    if not raw:
        return None
    base, _ = _spell_trait_base_and_value(raw)
    normalized = SPELL_WEAPON_SYNONYMS.get(base, base.replace(" ", "_"))
    return normalized.casefold() if normalized else base.replace(" ", "_").casefold()


def _filter_spell_weapon_abilities(items: list[dict]) -> list[dict]:
    filtered: list[dict] = []
    for entry in items or []:
        slug = (entry.get("slug") or "").strip()
        normalized = _spell_normalized_trait_slug(entry) or ""
        if normalized in FORBIDDEN_SPELL_WEAPON_TRAITS:
            continue
        raw_text = (entry.get("raw") or "").strip()
        filtered.append(
            {
                "slug": slug or "__custom__",
                "value": entry.get("value", ""),
                "label": entry.get("label", ""),
                "raw": raw_text,
                "description": entry.get("description", ""),
            }
        )
    return filtered




def _ensure_spell_weapon_has_lock_on(items: list[dict]) -> list[dict]:
    has_lock_on = any(
        (_spell_normalized_trait_slug(entry) or "") == "namierzanie"
        for entry in (items or [])
    )
    if has_lock_on:
        return list(items or [])

    definition = SPELL_WEAPON_DEFINITION_MAP.get("namierzanie")
    label = definition.display_name() if definition else "Namierzanie"
    description = definition.description if definition else ""
    normalized = _filter_spell_weapon_abilities(items)
    normalized.append(
        {
            "slug": "namierzanie",
            "value": "",
            "label": label,
            "raw": label,
            "description": description,
        }
    )
    return normalized

def _normalize_spell_weapon_ability_items(items: list) -> list[dict]:
    # Accept either dict trait entries (form parse) or plain trait strings
    # (the cost-preview JS sends strings); return the dict shape helpers expect.
    result: list[dict] = []
    for entry in items or []:
        if isinstance(entry, dict):
            result.append(entry)
            continue
        if not isinstance(entry, str):
            continue
        text = entry.strip()
        if not text:
            continue
        base, value = _spell_trait_base_and_value(text)
        slug = SPELL_WEAPON_SYNONYMS.get(base, base.replace(" ", "_"))
        result.append(
            {
                "slug": slug or "__custom__",
                "value": value,
                "label": text,
                "raw": text,
                "description": "",
            }
        )
    return result


def _parse_spell_weapon_ability_payload(text: str | None) -> list[dict]:
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    result: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        result.append(
            {
                "slug": item.get("slug"),
                "value": item.get("value", ""),
                "label": item.get("label", ""),
                "raw": item.get("raw", ""),
                "description": item.get("description", ""),
            }
        )
    return result


def _serialize_spell_weapon_tags(items: list[dict]) -> str:
    entries: list[str] = []
    for item in items or []:
        slug = (item.get("slug") or "").strip()
        normalized = _spell_normalized_trait_slug(item) or ""
        if normalized in FORBIDDEN_SPELL_WEAPON_TRAITS:
            continue
        if slug == "__custom__" or not slug:
            raw = (item.get("raw") or "").strip()
            if not raw:
                continue
            entries.append(raw)
            continue
        definition = SPELL_WEAPON_DEFINITION_MAP.get(normalized)
        if not definition:
            continue
        value = item.get("value")
        value_text = str(value).strip() if value is not None else ""
        if definition.value_label and not value_text:
            entries.append(definition.display_name())
        else:
            entries.append(
                ability_catalog.display_with_value(definition, value_text)
            )
    return ", ".join(entries)


def _spell_weapon_form_values(
    weapon: models.Weapon | None,
    difficulty: int = costs.SPELL_DIFFICULTY_DEFAULT,
) -> dict:
    quality = costs.clamp_spell_difficulty(difficulty)
    if not weapon:
        return {
            "name": "",
            "range": "",
            "attacks": "1",
            "ap": "0",
            "notes": "",
            "abilities": [],
            "quality": quality,
        }
    return {
        "name": weapon.effective_name,
        "range": weapon.effective_range,
        "attacks": str(weapon.display_attacks),
        "ap": str(weapon.effective_ap),
        "notes": weapon.effective_notes or "",
        "abilities": _ensure_spell_weapon_has_lock_on(_spell_weapon_tags_payload(weapon.effective_tags)),
        "quality": quality,
    }


def _spell_weapon_for_cost(
    weapon: models.Weapon | None, form_values: dict | None
) -> models.Weapon | None:
    # The weapon to cost: the stored one when no form is posted, otherwise a
    # temp weapon built once from the form payload (reused across difficulties).
    if not form_values:
        return weapon
    try:
        attacks_value = _spell_parse_optional_float(form_values.get("attacks"))
        ap_value = _spell_parse_optional_int(form_values.get("ap"))
    except ValueError:
        return None
    weapon_tags = _serialize_spell_weapon_tags(
        _ensure_spell_weapon_has_lock_on(
            _normalize_spell_weapon_ability_items(form_values.get("abilities") or [])
        )
    )
    return models.Weapon(
        name=form_values.get("name", ""),
        range=str(form_values.get("range", "") or "").strip(),
        attacks=1.0 if attacks_value is None else attacks_value,
        ap=0 if ap_value is None else ap_value,
        tags=weapon_tags or None,
        notes=str(form_values.get("notes") or "").strip() or None,
    )


def _spell_weapon_token_and_point(
    weapon: models.Weapon, difficulty: int
) -> tuple[int, int]:
    cost_value = costs.weapon_cost(weapon, unit_quality=difficulty, use_cached=False)
    return costs.spell_weapon_token_cost(cost_value), int(round(cost_value))


def _spell_weapon_cost(
    weapon: models.Weapon | None, form_values: dict | None
) -> tuple[int | None, int | None]:
    target = _spell_weapon_for_cost(weapon, form_values)
    if target is None:
        return None, None
    difficulty = costs.clamp_spell_difficulty((form_values or {}).get("quality"))
    return _spell_weapon_token_and_point(target, difficulty)


def _spell_weapon_cost_map(
    weapon: models.Weapon | None, form_values: dict | None
) -> tuple[dict[str, int], dict[str, int]]:
    # Build the weapon once, then cost it at every difficulty (2..6).
    target = _spell_weapon_for_cost(weapon, form_values)
    tokens: dict[str, int] = {}
    points: dict[str, int] = {}
    if target is None:
        return tokens, points
    for difficulty in range(costs.SPELL_DIFFICULTY_MIN, costs.SPELL_DIFFICULTY_MAX + 1):
        token, point = _spell_weapon_token_and_point(target, difficulty)
        tokens[str(difficulty)] = token
        points[str(difficulty)] = point
    return tokens, points


def _spell_weapon_form_context(
    request: Request,
    army: models.Army,
    user: models.User,
    *,
    weapon: models.Weapon | None,
    form_values: dict,
    error: str | None = None,
) -> dict:
    token_cost, point_cost = _spell_weapon_cost(weapon, form_values)
    return {
        "request": request,
        "user": user,
        "armory": army.armory,
        "army": army,
        "weapon": weapon,
        "form_values": form_values,
        "range_options": SPELL_RANGE_OPTIONS,
        "parent_defaults": None,
        "weapon_abilities": SPELL_WEAPON_DEFINITION_PAYLOAD,
        "error": error,
        "cancel_url": f"/armies/{army.id}/spells",
        "allow_variants": False,
        "spell_cost": token_cost,
        "spell_point_cost": point_cost,
        "spell_difficulties": list(range(costs.SPELL_DIFFICULTY_MIN, costs.SPELL_DIFFICULTY_MAX + 1)),
        "spell_quality": costs.clamp_spell_difficulty((form_values or {}).get("quality")),
    }


def _unit_weapon_payload(unit: models.Unit | None) -> list[dict]:
    if not unit:
        return []
    payload: list[dict] = []
    seen: set[int] = set()
    primary_id: int | None = None
    if getattr(unit, "default_weapon_id", None):
        primary_id = unit.default_weapon_id
    elif getattr(unit, "default_weapon", None) and getattr(unit.default_weapon, "id", None):
        primary_id = unit.default_weapon.id
    for link in getattr(unit, "weapon_links", []):
        if link.weapon_id is None:
            continue
        name = link.weapon.effective_name if link.weapon else ""
        is_default_flag = bool(getattr(link, "is_default", False))
        count_raw = getattr(link, "default_count", None)
        try:
            count_value = int(count_raw)
        except (TypeError, ValueError):
            count_value = 1 if is_default_flag else 0
        if count_value < 0:
            count_value = 0
        if not is_default_flag and count_value > 0:
            is_default_flag = True
        if not is_default_flag:
            count_value = 0
        is_primary = bool(getattr(link, "is_primary", False))
        if (
            not is_primary
            and primary_id is not None
            and link.weapon_id == primary_id
            and count_value > 0
        ):
            is_primary = True
        range_value = costs.normalize_range_value(
            link.weapon.effective_range if link.weapon else None
        )
        category = "ranged" if range_value > 0 else "melee"
        payload.append(
            {
                "weapon_id": link.weapon_id,
                "name": name,
                "is_default": is_default_flag,
                "is_primary": is_primary,
                "count": count_value,
                "range_value": range_value,
                "category": category,
            }
        )
        seen.add(link.weapon_id)
    if (
        getattr(unit, "default_weapon", None)
        and unit.default_weapon_id
        and unit.default_weapon_id not in seen
    ):
        range_value = costs.normalize_range_value(unit.default_weapon.effective_range)
        category = "ranged" if range_value > 0 else "melee"
        payload.append(
            {
                "weapon_id": unit.default_weapon_id,
                "name": unit.default_weapon.effective_name,
                "is_default": True,
                "is_primary": bool(primary_id == unit.default_weapon_id),
                "count": 1,
                "range_value": range_value,
                "category": category,
            }
        )
    return payload


def _parse_weapon_payload(
    db: Session, armory: models.Armory, text: str | None
) -> list[tuple[models.Weapon, bool, int]]:
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []

    def _parse_primary_flag(value: object) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value != 0
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "on", "yes"}
        return False

    pending_entries: list[tuple[int, dict[str, object]]] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        weapon_id = entry.get("weapon_id")
        if weapon_id is None:
            continue
        try:
            weapon_id = int(weapon_id)
        except (TypeError, ValueError):
            continue
        pending_entries.append((weapon_id, entry))

    if not pending_entries:
        return []

    weapon_ids = {weapon_id for weapon_id, _ in pending_entries}
    require_option_count(len(weapon_ids))
    weapon_stmt = (
        select(models.Weapon)
        .where(
            models.Weapon.id.in_(weapon_ids),
            models.Weapon.armory_id == armory.id,
            models.Weapon.army_id.is_(None),
        )
        .options(selectinload(models.Weapon.parent).selectinload(models.Weapon.parent))
    )
    weapon_map = {
        weapon.id: weapon
        for weapon in db.execute(weapon_stmt).scalars()
        if weapon is not None
    }

    records: list[dict[str, object]] = []
    seen: set[int] = set()
    for weapon_id, entry in pending_entries:
        if weapon_id in seen:
            continue
        weapon = weapon_map.get(weapon_id)
        if not weapon or not utils.is_armory_catalog_weapon(weapon):
            continue
        count_raw = entry.get("count")
        if count_raw is None:
            count_raw = entry.get("default_count")
        if count_raw is None:
            count_raw = 1 if entry.get("is_default") else 0
        try:
            count_value = int(count_raw)
        except (TypeError, ValueError):
            count_value = 1 if entry.get("is_default") else 0
        if count_value < 0:
            count_value = 0

        range_value = costs.normalize_range_value(weapon.effective_range)
        category = "ranged" if range_value > 0 else "melee"
        primary_raw = entry.get("is_primary")
        if primary_raw is None:
            primary_raw = entry.get("primary")
        if primary_raw is None:
            primary_raw = entry.get("is_primary_weapon")
        is_primary = _parse_primary_flag(primary_raw) if count_value > 0 else False

        records.append(
            {
                "weapon": weapon,
                "is_primary": is_primary,
                "count": count_value,
                "category": category,
            }
        )
        seen.add(weapon_id)

    results: list[tuple[models.Weapon, bool, int]] = []
    for record in records:
        weapon = record["weapon"]
        count_value = int(record["count"])
        is_primary = bool(record.get("is_primary")) and count_value > 0
        results.append((weapon, is_primary, count_value))
    return results


def _normalized_role_slug(slug: str | None) -> str | None:
    if not slug:
        return None
    normalized = costs.ability_identifier(slug)
    if normalized in costs.ROLE_SLUGS:
        return normalized
    text = str(slug).strip()
    while text.endswith(("?", "!")):
        text = text[:-1].strip()
    normalized = costs.ability_identifier(text)
    if normalized in costs.ROLE_SLUGS:
        return normalized
    return None


def _existing_role_entry(unit: models.Unit) -> dict[str, object] | None:
    for entry in utils.passive_flags_to_payload(getattr(unit, "flags", None)):
        slug = _normalized_role_slug(entry.get("slug"))
        if not slug:
            continue
        return {
            "slug": slug,
            "is_default": bool(entry.get("is_default", True)),
        }
    return None


def _infer_unit_role_slug(unit: models.Unit) -> str | None:
    roster_unit = SimpleNamespace(unit=unit, count=1, extra_weapons_json=None)
    totals = costs.roster_unit_role_totals(roster_unit)
    warrior = float(totals.get("wojownik") or 0.0)
    shooter = float(totals.get("strzelec") or 0.0)
    if warrior <= 0.0 and shooter <= 0.0:
        return None
    if shooter > warrior:
        return "strzelec"
    if warrior > shooter:
        return "wojownik"
    for weapon, count in unit.default_weapon_loadout:
        if not weapon or count <= 0:
            continue
        try:
            range_value = costs.normalize_range_value(weapon.effective_range)
        except Exception:  # pragma: no cover - fallback for unexpected data
            range_value = 0
        if range_value > 0:
            return "strzelec"
    return "wojownik"


def _apply_unit_form_data(
    unit: models.Unit,
    *,
    name: str,
    quality: int,
    defense: int,
    toughness: int,
    typical_models: int | None = None,
    base_size: str | None = None,
    passive_items: list[dict],
    active_items: list[dict],
    aura_items: list[dict],
    weapon_entries: list[tuple[models.Weapon, bool, int]],
    db: Session,
) -> None:
    require_option_count(len(weapon_entries) + len(passive_items) + len(active_items) + len(aura_items))
    existing_role = _existing_role_entry(unit)

    sanitized_passives: list[dict] = []
    payload_role: dict[str, object] | None = None
    for item in passive_items:
        if not isinstance(item, dict):
            continue
        slug_text = str(item.get("slug") or "").strip()
        if not slug_text:
            continue
        normalized_role = _normalized_role_slug(slug_text)
        if normalized_role:
            payload_role = {
                "slug": normalized_role,
                "is_default": bool(item.get("is_default", True)),
            }
            continue
        entry = dict(item)
        entry["slug"] = slug_text
        if slug_text.startswith(utils.ARMY_RULE_OFF_PREFIX):
            label_hint = (
                entry.get("value")
                or entry.get("label")
                or entry.get("base_label")
                or entry.get("raw")
            )
            base_label, _, _ = utils.army_rule_disabled_texts(
                slug_text,
                label_hint,
            )
            entry["value"] = base_label
        sanitized_passives.append(entry)

    unit.name = name
    unit.quality = quality
    unit.defense = defense
    unit.toughness = toughness
    if typical_models is None:
        try:
            typical_models = unit.typical_model_count
        except AttributeError:
            typical_models = getattr(unit, "typical_models", 1)
    try:
        normalized_models = int(typical_models)
    except (TypeError, ValueError):
        normalized_models = 1
    if normalized_models < 1:
        normalized_models = 1
    require_model_count(normalized_models)
    default_weapons = sum(count for _, _, count in weapon_entries)
    require_equipment_count(default_weapons * normalized_models)
    unit.typical_models = normalized_models
    if base_size not in costs.BASE_SIZE_MELEE_LIMITS:
        base_size = getattr(unit, "base_size", None) or costs.DEFAULT_BASE_SIZE
    unit.base_size = base_size
    unit.flags = utils.passive_payload_to_flags(sanitized_passives)

    weapon_links: list[models.UnitWeapon] = []
    fallback_weapon = None
    primary_candidates: list[models.Weapon] = []
    # weapon_entries contain (weapon, is_primary, default_count) tuples
    for weapon, is_primary, count in weapon_entries:
        weapon_id = getattr(weapon, "id", None)
        link = models.UnitWeapon(
            weapon=weapon,
            weapon_id=weapon_id,
            is_default=count > 0,
            default_count=count,
        )
        link.is_primary = bool(is_primary and count > 0)
        weapon_links.append(link)
        if fallback_weapon is None and count > 0:
            fallback_weapon = weapon
        if link.is_primary and weapon is not None:
            primary_candidates.append(weapon)
    for index, link in enumerate(weapon_links):
        link.position = index
    if primary_candidates:
        unit.default_weapon = primary_candidates[0]
    else:
        unit.default_weapon = fallback_weapon
    unit.weapon_links = weapon_links

    ability_links = (
        ability_registry.build_unit_abilities(db, active_items, "active")
        + ability_registry.build_unit_abilities(db, aura_items, "aura")
    )
    require_equipment_count(
        (default_weapons + sum(_ability_link_is_default(link) for link in ability_links)) * normalized_models
    )
    for index, link in enumerate(ability_links):
        link.position = index
    unit.abilities = ability_links

    role_entry = payload_role or existing_role
    if role_entry is None:
        inferred_slug = _infer_unit_role_slug(unit)
        if inferred_slug:
            role_entry = {"slug": inferred_slug, "is_default": True}

    if role_entry:
        final_passives = list(sanitized_passives) + [role_entry]
    else:
        final_passives = sanitized_passives

    unit.flags = utils.passive_payload_to_flags(final_passives)

    custom_names: dict[str, str] = {}
    for item in sanitized_passives:
        raw_custom = item.get("custom_name")
        if not isinstance(raw_custom, str):
            continue
        custom = raw_custom.strip()
        if not custom:
            continue
        slug = str(item.get("slug") or "").strip()
        value = str(item.get("value") or "").strip()
        key = f"{slug}={value}" if value else slug
        custom_names[key] = custom
    unit.passive_custom_names_json = (
        json.dumps(custom_names, ensure_ascii=False) if custom_names else None
    )


@router.get("", response_class=HTMLResponse)
def list_armies(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user(optional=True)),
):
    if not current_user:
        return RedirectResponse(url="/auth/login", status_code=303)

    query = (
        select(
            models.Army,
            func.count(models.Unit.id).label("unit_count"),
        )
        .outerjoin(models.Unit)
        .options(selectinload(models.Army.owner))
        .group_by(models.Army.id)
        .order_by(models.Army.name)
    )
    if not current_user.is_admin:
        query = query.where(
            or_(
                models.Army.owner_id == current_user.id,
                models.Army.owner_id.is_(None),
            )
        )
    rows = db.execute(query).all()
    armies: list[models.Army] = []
    for row in rows:
        army, unit_count = row
        army.unit_count = unit_count or 0
        armies.append(army)
    mine, global_items, others = utils.split_owned(armies, current_user)
    return templates.TemplateResponse(
        "armies_list.html",
        {
            "request": request,
            "user": current_user,
            "mine": mine,
            "global_items": global_items,
            "others": others,
        },
    )


@router.post("/{army_id}/takeover")
def takeover_army(
    army_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    if not army:
        raise HTTPException(status_code=404)
    if not current_user.is_admin:
        raise HTTPException(
            status_code=403,
            detail="Brak uprawnień do przejęcia armii",
        )
    army.owner_id = None
    db.commit()
    return RedirectResponse(url="/armies", status_code=303)


@router.get("/new", response_class=HTMLResponse)
def new_army_form(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user(optional=True)),
):
    if not current_user:
        return RedirectResponse(url="/auth/login", status_code=303)
    default_ruleset = _get_default_ruleset(db)
    armories = _available_armories(db, current_user)
    selected_armory_id = armories[0].id if armories else None
    return templates.TemplateResponse(
        "army_form.html",
        {
            "request": request,
            "user": current_user,
            "default_ruleset": default_ruleset,
            "army": None,
            "armories": armories,
            "selected_armory_id": selected_armory_id,
            "is_global": False,
            "error": None,
        },
    )


@router.post("/new")
def create_army(
    request: Request,
    name: str = Form(...),
    armory_id: str = Form(...),
    is_global: str | None = Form(None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    ruleset = _get_default_ruleset(db)
    if not ruleset:
        raise HTTPException(status_code=404)
    is_global_flag = _parse_bool(is_global)
    try:
        armory_pk = int(armory_id)
    except ValueError:
        armory = None
    else:
        armory = db.get(models.Armory, armory_pk)

    if not armory:
        armories = _available_armories(db, current_user)
        selected_id = armories[0].id if armories else None
        return templates.TemplateResponse(
            "army_form.html",
            {
                "request": request,
                "user": current_user,
                "default_ruleset": ruleset,
                "army": None,
                "armories": armories,
                "selected_armory_id": selected_id,
                "is_global": is_global_flag,
                "error": "Wybrana zbrojownia nie istnieje.",
            },
        )

    if not current_user.is_admin and armory.owner_id not in (None, current_user.id):
        armories = _available_armories(db, current_user)
        selected_id = armories[0].id if armories else None
        return templates.TemplateResponse(
            "army_form.html",
            {
                "request": request,
                "user": current_user,
                "default_ruleset": ruleset,
                "army": None,
                "armories": armories,
                "selected_armory_id": selected_id,
                "is_global": is_global_flag,
                "error": "Brak uprawnień do wybranej zbrojowni.",
            },
        )

    if is_global_flag and armory.owner_id is not None:
        armories = _available_armories(db, current_user)
        selected_id = armory.id if armory else (armories[0].id if armories else None)
        return templates.TemplateResponse(
            "army_form.html",
            {
                "request": request,
                "user": current_user,
                "default_ruleset": ruleset,
                "army": None,
                "armories": armories,
                "selected_armory_id": selected_id,
                "is_global": is_global_flag,
                "error": "Globalna armia wymaga globalnej zbrojowni.",
            },
        )

    owner_id = current_user.id
    if is_global_flag:
        if not current_user.is_admin:
            raise HTTPException(
                status_code=403,
                detail="Tylko administrator może tworzyć globalne armie",
            )
        owner_id = None

    army = models.Army(
        name=name,
        ruleset=ruleset,
        owner_id=owner_id,
        armory=armory,
    )
    db.add(army)
    db.commit()
    return RedirectResponse(url=f"/armies/{army.id}", status_code=303)




@router.post("/{army_id}/delete")
def delete_army(
    army_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    if not army:
        raise HTTPException(status_code=404)
    _ensure_army_edit_access(army, current_user)

    has_rosters = db.execute(
        select(models.Roster.id).where(models.Roster.army_id == army.id)
    ).first()
    if has_rosters:
        raise HTTPException(status_code=400, detail="Armia jest używana przez rozpiskę")

    db.delete(army)
    db.commit()
    return RedirectResponse(url="/armies", status_code=303)


@router.post("/{army_id}/copy")
def copy_army(
    army_id: int,
    name: str = Form(...),
    is_global: str | None = Form(None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    source = (
        db.execute(
            select(models.Army)
            .options(
                selectinload(models.Army.units).options(
                    selectinload(models.Unit.weapon_links).selectinload(
                        models.UnitWeapon.weapon
                    ),
                    selectinload(models.Unit.default_weapon),
                    selectinload(models.Unit.abilities).selectinload(
                        models.UnitAbility.ability
                    ),
                ),
                selectinload(models.Army.spells).selectinload(models.ArmySpell.weapon),
            )
            .where(models.Army.id == army_id)
        )
        .scalars()
        .first()
    )
    if not source:
        raise HTTPException(status_code=404)
    _ensure_army_view_access(source, current_user)

    cleaned_name = name.strip()
    if not cleaned_name:
        raise HTTPException(status_code=400, detail="Nazwa kopii jest wymagana")

    owner_id = current_user.id
    if _parse_bool(is_global):
        if not current_user.is_admin:
            raise HTTPException(
                status_code=403,
                detail="Tylko administrator może tworzyć globalne armie",
            )
        owner_id = None

    new_army = models.Army(
        name=cleaned_name,
        owner_id=owner_id,
        ruleset=source.ruleset,
        armory=source.armory,
        passive_rules=source.passive_rules,
    )
    db.add(new_army)
    db.flush()

    _clone_army_contents(db, source, new_army, link_parent_units=False)
    db.commit()

    return RedirectResponse(url=f"/armies/{new_army.id}", status_code=303)


@router.post("/{army_id}/variant")
def create_army_variant(
    army_id: int,
    name: str = Form(...),
    is_global: str | None = Form(None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    base_army = (
        db.execute(
            select(models.Army)
            .options(
                selectinload(models.Army.units).options(
                    selectinload(models.Unit.weapon_links).selectinload(
                        models.UnitWeapon.weapon
                    ),
                    selectinload(models.Unit.default_weapon),
                    selectinload(models.Unit.abilities).selectinload(
                        models.UnitAbility.ability
                    ),
                ),
                selectinload(models.Army.spells).selectinload(models.ArmySpell.weapon),
            )
            .where(models.Army.id == army_id)
        )
        .scalars()
        .first()
    )
    if not base_army:
        raise HTTPException(status_code=404)
    _ensure_army_view_access(base_army, current_user)

    cleaned_name = name.strip()
    if not cleaned_name:
        raise HTTPException(status_code=400, detail="Nazwa wariantu jest wymagana")

    owner_id = current_user.id
    if _parse_bool(is_global):
        if not current_user.is_admin:
            raise HTTPException(
                status_code=403,
                detail="Tylko administrator może tworzyć globalne armie",
            )
        owner_id = None

    variant = models.Army(
        name=cleaned_name,
        owner_id=owner_id,
        ruleset=base_army.ruleset,
        armory=base_army.armory,
        parent=base_army,
        passive_rules=base_army.passive_rules,
    )
    db.add(variant)
    db.flush()

    _clone_army_contents(db, base_army, variant, link_parent_units=True)
    db.commit()

    return RedirectResponse(url=f"/armies/{variant.id}", status_code=303)


@router.post("/{army_id}/spells/weapon-cost-preview")
def spell_weapon_cost_preview(
    army_id: int,
    payload: dict | None = Body(default=None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    if not army:
        raise HTTPException(status_code=404)
    _ensure_army_view_access(army, current_user)
    form_values = payload if isinstance(payload, dict) else {}
    tokens, points = _spell_weapon_cost_map(None, form_values)
    selected = str(costs.clamp_spell_difficulty(form_values.get("quality")))
    return JSONResponse(
        {
            "spell_cost": tokens.get(selected),
            "point_cost": points.get(selected),
            "tokens": tokens,
            "points": points,
        }
    )


@router.post("/{army_id}/spells/ability-cost-preview")
def spell_ability_cost_preview(
    army_id: int,
    payload: dict | None = Body(default=None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    if not army:
        raise HTTPException(status_code=404)
    _ensure_army_view_access(army, current_user)
    data = payload if isinstance(payload, dict) else {}
    ability = None
    raw_id = data.get("ability_id")
    if raw_id not in (None, ""):
        try:
            ability = db.get(models.Ability, int(raw_id))
        except (TypeError, ValueError):
            ability = None
    if not ability or ability.type != "active":
        return JSONResponse({"point_cost": 0, "tokens": {}})
    slug = ability_registry.ability_slug(ability)
    if slug in FORBIDDEN_SPELL_SLUGS:
        return JSONResponse({"point_cost": 0, "tokens": {}})
    raw_value = data.get("value")
    value = str(raw_value).strip()[:120] if raw_value not in (None, "") else None
    point_cost = _ability_spell_point_cost(ability, value)
    tokens = {
        str(d): costs.spell_ability_token_cost(point_cost, d)
        for d in range(costs.SPELL_DIFFICULTY_MIN, costs.SPELL_DIFFICULTY_MAX + 1)
    }
    return JSONResponse({"point_cost": int(round(max(point_cost, 0.0))), "tokens": tokens})


@router.get("/{army_id}/spells", response_class=HTMLResponse)
def edit_army_spells(
    army_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    if not army:
        raise HTTPException(status_code=404)
    # View-only armies (e.g. global armies for non-admins) may still inspect
    # the spell list; mutating routes below stay gated on edit access.
    _ensure_army_view_access(army, current_user)
    return templates.TemplateResponse(
        "army_spells.html",
        _spell_page_context(request, army, current_user, db),
    )


def _validate_spell_capacity(
    army: models.Army, request: Request, current_user: models.User, db: Session
):
    if len(getattr(army, "spells", []) or []) >= MAX_ARMY_SPELLS:
        context = _spell_page_context(
            request,
            army,
            current_user,
            db,
            error="Osiągnięto maksymalną liczbę mocy.",
        )
        return templates.TemplateResponse(
            "army_spells.html", context, status_code=400
        )
    return None


@router.get("/{army_id}/spells/weapons/new", response_class=HTMLResponse)
def new_spell_weapon_form(
    army_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    if not army:
        raise HTTPException(status_code=404)
    _ensure_army_edit_access(army, current_user)

    capacity_response = _validate_spell_capacity(army, request, current_user, db)
    if capacity_response is not None:
        return capacity_response

    return templates.TemplateResponse(
        "armory_weapon_form.html",
        _spell_weapon_form_context(
            request,
            army,
            current_user,
            weapon=None,
            form_values=_spell_weapon_form_values(None),
        ),
    )


@router.post("/{army_id}/spells/weapons/new")
def create_spell_weapon(
    army_id: int,
    request: Request,
    name: str = Form(...),
    range: str = Form(""),
    attacks: str = Form("1"),
    ap: str = Form("0"),
    abilities: str | None = Form(None),
    notes: str | None = Form(None),
    quality: str = Form("4"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    if not army:
        raise HTTPException(status_code=404)
    _ensure_army_edit_access(army, current_user)

    capacity_response = _validate_spell_capacity(army, request, current_user, db)
    if capacity_response is not None:
        return capacity_response

    ability_items = _ensure_spell_weapon_has_lock_on(_filter_spell_weapon_abilities(
        _parse_spell_weapon_ability_payload(abilities)
    ))
    form_values = {
        "name": name,
        "range": range,
        "attacks": attacks,
        "ap": ap,
        "notes": notes or "",
        "abilities": ability_items,
        "quality": costs.clamp_spell_difficulty(quality),
    }
    cleaned_name = name.strip()
    if not cleaned_name:
        return templates.TemplateResponse(
            "armory_weapon_form.html",
            _spell_weapon_form_context(
                request,
                army,
                current_user,
                weapon=None,
                form_values=form_values,
                error="Nazwa broni jest wymagana.",
            ),
            status_code=400,
        )

    try:
        attacks_value = _spell_parse_optional_float(attacks)
        ap_value = _spell_parse_optional_int(ap)
    except ValueError as exc:
        return templates.TemplateResponse(
            "armory_weapon_form.html",
            _spell_weapon_form_context(
                request,
                army,
                current_user,
                weapon=None,
                form_values=form_values,
                error=str(exc),
            ),
            status_code=400,
        )

    if attacks_value is None:
        attacks_value = 1.0
    if ap_value is None:
        ap_value = 0

    cleaned_range = range.strip()
    tags_text = _serialize_spell_weapon_tags(ability_items)
    cleaned_notes = (notes or "").strip()

    weapon = models.Weapon(
        armory=army.armory,
        army=army,
        owner_id=army.owner_id,
        name=cleaned_name,
        range=cleaned_range,
        attacks=attacks_value,
        ap=ap_value,
        tags=tags_text or None,
        notes=cleaned_notes or None,
    )
    weapon.cached_cost = costs.weapon_cost(weapon)
    db.add(weapon)

    difficulty = costs.clamp_spell_difficulty(quality)
    base_label, description, cost = _weapon_spell_details(weapon, difficulty)
    custom_text = _normalized_custom_name(cleaned_name)
    spell = models.ArmySpell(
        army=army,
        kind="weapon",
        weapon=weapon,
        base_label=base_label,
        description=description,
        cost=cost,
        cast_difficulty=difficulty,
        position=_next_spell_position(army),
        custom_name=custom_text or None,
    )
    db.add(spell)
    _resequence_spells(army)
    db.commit()
    return RedirectResponse(
        url=f"/armies/{army.id}/spells",
        status_code=303,
    )


def _get_spell_weapon(
    db: Session, army: models.Army, weapon_id: int
) -> models.Weapon:
    weapon = db.get(models.Weapon, weapon_id)
    if not weapon or weapon.army_id != army.id:
        raise HTTPException(status_code=404)
    return weapon


@router.get(
    "/{army_id}/spells/weapons/{weapon_id}/edit", response_class=HTMLResponse
)
def edit_spell_weapon_form(
    army_id: int,
    weapon_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    if not army:
        raise HTTPException(status_code=404)
    _ensure_army_edit_access(army, current_user)
    weapon = _get_spell_weapon(db, army, weapon_id)
    linked_spell = (
        db.execute(
            select(models.ArmySpell)
            .where(models.ArmySpell.army_id == army.id)
            .where(models.ArmySpell.weapon_id == weapon.id)
        )
        .scalars()
        .first()
    )
    difficulty = costs.clamp_spell_difficulty(
        getattr(linked_spell, "cast_difficulty", None) if linked_spell else None
    )

    return templates.TemplateResponse(
        "armory_weapon_form.html",
        _spell_weapon_form_context(
            request,
            army,
            current_user,
            weapon=weapon,
            form_values=_spell_weapon_form_values(weapon, difficulty),
        ),
    )


@router.post("/{army_id}/spells/weapons/{weapon_id}/edit")
def update_spell_weapon(
    army_id: int,
    weapon_id: int,
    request: Request,
    name: str = Form(...),
    range: str = Form(""),
    attacks: str = Form("1"),
    ap: str = Form("0"),
    abilities: str | None = Form(None),
    notes: str | None = Form(None),
    quality: str = Form("4"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    if not army:
        raise HTTPException(status_code=404)
    _ensure_army_edit_access(army, current_user)
    weapon = _get_spell_weapon(db, army, weapon_id)

    ability_items = _ensure_spell_weapon_has_lock_on(_filter_spell_weapon_abilities(
        _parse_spell_weapon_ability_payload(abilities)
    ))
    form_values = {
        "name": name,
        "range": range,
        "attacks": attacks,
        "ap": ap,
        "notes": notes or "",
        "abilities": ability_items,
        "quality": costs.clamp_spell_difficulty(quality),
    }

    cleaned_name = name.strip()
    if not cleaned_name:
        return templates.TemplateResponse(
            "armory_weapon_form.html",
            _spell_weapon_form_context(
                request,
                army,
                current_user,
                weapon=weapon,
                form_values=form_values,
                error="Nazwa broni jest wymagana.",
            ),
            status_code=400,
        )

    try:
        attacks_value = _spell_parse_optional_float(attacks)
        ap_value = _spell_parse_optional_int(ap)
    except ValueError as exc:
        return templates.TemplateResponse(
            "armory_weapon_form.html",
            _spell_weapon_form_context(
                request,
                army,
                current_user,
                weapon=weapon,
                form_values=form_values,
                error=str(exc),
            ),
            status_code=400,
        )

    if attacks_value is None:
        attacks_value = weapon.attacks if weapon.attacks is not None else 1.0
    if ap_value is None:
        ap_value = weapon.ap if weapon.ap is not None else 0

    cleaned_range = range.strip()
    tags_text = _serialize_spell_weapon_tags(ability_items)
    cleaned_notes = (notes or "").strip()

    weapon.name = cleaned_name
    weapon.range = cleaned_range
    weapon.attacks = attacks_value
    weapon.ap = ap_value
    weapon.tags = tags_text or None
    weapon.notes = cleaned_notes or None
    weapon.owner_id = army.owner_id
    weapon.army = army
    weapon.armory = army.armory
    weapon.cached_cost = costs.weapon_cost(weapon)

    difficulty = costs.clamp_spell_difficulty(quality)
    base_label, description, cost = _weapon_spell_details(weapon, difficulty)
    normalized_name = _normalized_custom_name(cleaned_name)
    linked_spells = (
        db.execute(
            select(models.ArmySpell)
            .where(models.ArmySpell.army_id == army.id)
            .where(models.ArmySpell.weapon_id == weapon.id)
        )
        .scalars()
        .all()
    )
    for spell in linked_spells:
        spell.custom_name = normalized_name or None
        spell.base_label = base_label
        spell.description = description
        spell.cost = cost
        spell.cast_difficulty = difficulty

    db.commit()
    return RedirectResponse(
        url=f"/armies/{army.id}/spells",
        status_code=303,
    )


def _resolve_ability_spell_fields(
    db: Session, ability_id: int, ability_value: str | None, cast_difficulty: int
) -> tuple[dict | None, str | None]:
    # Shared validation/derivation for add + edit of ability spells.
    ability = db.get(models.Ability, ability_id)
    if not ability or ability.type != "active":
        return None, "Nieprawidłowa zdolność."
    slug = ability_registry.ability_slug(ability)
    if slug in FORBIDDEN_SPELL_SLUGS:
        return None, "Zdolność nie może być użyta jako moc."
    definition = ability_catalog.find_definition(slug) if slug else None
    requires_value = bool(definition and definition.value_label)
    raw_value = (ability_value or "").strip()
    if requires_value and not raw_value:
        return None, "Zdolność wymaga podania wartości."
    if definition and definition.value_choices:
        valid_values: set[str] = set()
        for choice in definition.value_choices:
            choice_value = choice.get("value") if isinstance(choice, dict) else choice
            if choice_value is not None:
                valid_values.add(str(choice_value))
        if valid_values and raw_value and raw_value not in valid_values:
            return None, "Wybrano nieprawidłową wartość zdolności."
    value_text = raw_value[:120] if raw_value else None
    difficulty = costs.clamp_spell_difficulty(cast_difficulty)
    base_label, description, cost = _ability_spell_details(ability, value_text, difficulty)
    return (
        {
            "ability": ability,
            "value_text": value_text,
            "difficulty": difficulty,
            "base_label": base_label,
            "description": description,
            "cost": cost,
        },
        None,
    )


@router.post("/{army_id}/spells/add-ability")
def add_army_spell_ability(
    army_id: int,
    request: Request,
    ability_id: int = Form(...),
    ability_value: str | None = Form(None),
    custom_name: str | None = Form(None),
    cast_difficulty: int = Form(4),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    if not army:
        raise HTTPException(status_code=404)
    _ensure_army_edit_access(army, current_user)

    capacity_response = _validate_spell_capacity(army, request, current_user, db)
    if capacity_response is not None:
        return capacity_response

    fields, error = _resolve_ability_spell_fields(
        db, ability_id, ability_value, cast_difficulty
    )
    if error:
        context = _spell_page_context(request, army, current_user, db, error=error)
        return templates.TemplateResponse("army_spells.html", context, status_code=400)

    custom_text = _normalized_custom_name(custom_name)
    spell = models.ArmySpell(
        army=army,
        kind="ability",
        ability=fields["ability"],
        ability_value=fields["value_text"],
        base_label=fields["base_label"],
        description=fields["description"],
        cost=fields["cost"],
        cast_difficulty=fields["difficulty"],
        position=_next_spell_position(army),
        custom_name=custom_text or None,
    )
    db.add(spell)
    _resequence_spells(army)
    db.commit()
    return RedirectResponse(
        url=f"/armies/{army.id}/spells",
        status_code=303,
    )


@router.get("/{army_id}/spells/abilities/{spell_id}/edit", response_class=HTMLResponse)
def edit_army_spell_ability_form(
    army_id: int,
    spell_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    if not army:
        raise HTTPException(status_code=404)
    _ensure_army_edit_access(army, current_user)
    spell = db.get(models.ArmySpell, spell_id)
    if not spell or spell.army_id != army.id or spell.kind != "ability":
        raise HTTPException(status_code=404)
    return templates.TemplateResponse(
        "army_spells.html",
        _spell_page_context(request, army, current_user, db, editing_spell=spell),
    )


@router.post("/{army_id}/spells/abilities/{spell_id}/update")
def update_army_spell_ability(
    army_id: int,
    spell_id: int,
    request: Request,
    ability_id: int = Form(...),
    ability_value: str | None = Form(None),
    custom_name: str | None = Form(None),
    cast_difficulty: int = Form(4),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    if not army:
        raise HTTPException(status_code=404)
    _ensure_army_edit_access(army, current_user)
    spell = db.get(models.ArmySpell, spell_id)
    if not spell or spell.army_id != army.id or spell.kind != "ability":
        raise HTTPException(status_code=404)
    fields, error = _resolve_ability_spell_fields(
        db, ability_id, ability_value, cast_difficulty
    )
    if error:
        context = _spell_page_context(
            request, army, current_user, db, error=error, editing_spell=spell
        )
        return templates.TemplateResponse("army_spells.html", context, status_code=400)
    custom_text = _normalized_custom_name(custom_name)
    spell.ability = fields["ability"]
    spell.ability_value = fields["value_text"]
    spell.base_label = fields["base_label"]
    spell.description = fields["description"]
    spell.cost = fields["cost"]
    spell.cast_difficulty = fields["difficulty"]
    spell.custom_name = custom_text or None
    db.commit()
    return RedirectResponse(
        url=f"/armies/{army.id}/spells",
        status_code=303,
    )


@router.post("/{army_id}/spells/add-weapon")
def add_army_spell_weapon(
    army_id: int,
    request: Request,
    weapon_id: int = Form(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    if not army:
        raise HTTPException(status_code=404)
    _ensure_army_edit_access(army, current_user)

    capacity_response = _validate_spell_capacity(army, request, current_user, db)
    if capacity_response is not None:
        return capacity_response

    weapon = db.get(models.Weapon, weapon_id)
    if (
        not weapon
        or weapon.armory_id != army.armory_id
        or (weapon.army_id != army.id and not utils.is_armory_catalog_weapon(weapon))
    ):
        context = _spell_page_context(
            request,
            army,
            current_user,
            db,
            error="Nieprawidłowa broń.",
        )
        return templates.TemplateResponse("army_spells.html", context, status_code=400)

    base_label, description, cost = _weapon_spell_details(weapon)
    custom_text = _normalized_custom_name(weapon.effective_name)
    spell = models.ArmySpell(
        army=army,
        kind="weapon",
        weapon=weapon,
        base_label=base_label,
        description=description,
        cost=cost,
        position=_next_spell_position(army),
        custom_name=custom_text or None,
    )
    db.add(spell)
    _resequence_spells(army)
    db.commit()
    return RedirectResponse(
        url=f"/armies/{army.id}/spells",
        status_code=303,
    )


@router.post("/{army_id}/spells/{spell_id}/update")
def update_army_spell(
    army_id: int,
    spell_id: int,
    request: Request,
    custom_name: str | None = Form(None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    if not army:
        raise HTTPException(status_code=404)
    _ensure_army_edit_access(army, current_user)

    spell = db.get(models.ArmySpell, spell_id)
    if not spell or spell.army_id != army.id:
        raise HTTPException(status_code=404)

    if spell.kind == "weapon" and spell.weapon:
        custom_text = _normalized_custom_name(spell.weapon.effective_name)
    else:
        custom_text = _normalized_custom_name(custom_name)
    spell.custom_name = custom_text or None
    _resequence_spells(army)
    db.commit()
    return RedirectResponse(
        url=f"/armies/{army.id}/spells",
        status_code=303,
    )


@router.post("/{army_id}/spells/reorder")
def reorder_army_spells(
    army_id: int,
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    if not army:
        raise HTTPException(status_code=404)
    _ensure_army_edit_access(army, current_user)

    order = payload.get("order") if isinstance(payload, dict) else None
    if not isinstance(order, list):
        raise HTTPException(status_code=400, detail="Nieprawidłowa kolejność")

    spells = list(
        db.execute(
            select(models.ArmySpell)
            .where(models.ArmySpell.army_id == army.id)
            .order_by(models.ArmySpell.position, models.ArmySpell.id)
        )
        .scalars()
        .all()
    )
    spell_map = {s.id: s for s in spells}
    ordered = [spell_map[sid] for sid in order if sid in spell_map]
    ordered_ids = {s.id for s in ordered}
    remaining = [s for s in spells if s.id not in ordered_ids]
    merged = ordered + remaining
    _resequence_army_units(merged)
    db.commit()
    return JSONResponse({"ok": True})


@router.post("/{army_id}/spells/{spell_id}/move")
def move_army_spell(
    army_id: int,
    spell_id: int,
    direction: str = Form(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    if not army:
        raise HTTPException(status_code=404)
    _ensure_army_edit_access(army, current_user)

    normalized_direction = (direction or "").strip().lower()
    if normalized_direction not in {"up", "down"}:
        raise HTTPException(status_code=400, detail="Nieprawidłowy kierunek")

    spells = (
        db.execute(
            select(models.ArmySpell)
            .where(models.ArmySpell.army_id == army.id)
            .order_by(models.ArmySpell.position, models.ArmySpell.id)
        )
        .scalars()
        .all()
    )

    try:
        target = next(item for item in spells if item.id == spell_id)
    except StopIteration:
        raise HTTPException(status_code=404)

    moved = _move_unit_in_sequence(spells, target.id, normalized_direction)
    if not moved:
        return RedirectResponse(url=f"/armies/{army_id}/spells", status_code=303)

    _resequence_army_units(spells)
    db.commit()

    return RedirectResponse(url=f"/armies/{army_id}/spells", status_code=303)


@router.post("/{army_id}/spells/{spell_id}/delete")
def delete_army_spell(
    army_id: int,
    spell_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    if not army:
        raise HTTPException(status_code=404)
    _ensure_army_edit_access(army, current_user)

    spell = db.get(models.ArmySpell, spell_id)
    if not spell or spell.army_id != army.id:
        raise HTTPException(status_code=404)

    weapon = spell.weapon
    db.delete(spell)
    db.flush()
    if weapon and weapon.army_id == army.id:
        remaining = db.execute(
            select(models.ArmySpell.id).where(models.ArmySpell.weapon_id == weapon.id)
        ).first()
        if not remaining:
            db.delete(weapon)
    db.refresh(army, attribute_names=["spells"])
    _resequence_spells(army)
    db.commit()
    return RedirectResponse(
        url=f"/armies/{army.id}/spells",
        status_code=303,
    )


@router.post("/{army_id}/units/new")
def add_unit(
    army_id: int,
    name: str = Form(...),
    quality: int = Form(...),
    defense: int = Form(...),
    toughness: int = Form(...),
    typical_models: int = Form(1),
    weapons: str | None = Form(None),
    passive_abilities: str | None = Form(None),
    active_abilities: str | None = Form(None),
    aura_abilities: str | None = Form(None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    if not army:
        raise HTTPException(status_code=404)
    _ensure_army_edit_access(army, current_user)


    weapon_entries = _parse_weapon_payload(db, army.armory, weapons)
    passive_items = _parse_selection_payload(passive_abilities)
    active_items = _parse_selection_payload(active_abilities)
    aura_items = _parse_selection_payload(aura_abilities)

    unit = models.Unit(
        army=army,
        owner_id=army.owner_id if army.owner_id is not None else current_user.id,
    )
    max_position = (
        db.execute(
            select(func.max(models.Unit.position)).where(models.Unit.army_id == army.id)
        ).scalar_one_or_none()
        or -1
    )
    unit.position = max_position + 1
    _apply_unit_form_data(
        unit,
        name=name,
        quality=quality,
        defense=defense,
        toughness=toughness,
        typical_models=typical_models,
        passive_items=passive_items,
        active_items=active_items,
        aura_items=aura_items,
        weapon_entries=weapon_entries,
        db=db,
    )
    db.add(unit)
    db.commit()
    return RedirectResponse(url=f"/armies/{army_id}", status_code=303)


@router.post("/{army_id}/units/{unit_id}/move")
def move_army_unit(
    army_id: int,
    unit_id: int,
    direction: str = Form(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    if not army:
        raise HTTPException(status_code=404)
    _ensure_army_edit_access(army, current_user)

    normalized_direction = (direction or "").strip().lower()
    if normalized_direction not in {"up", "down"}:
        raise HTTPException(status_code=400, detail="Nieprawidłowy kierunek")

    target = db.get(models.Unit, unit_id)
    if not target or target.army_id != army.id:
        raise HTTPException(status_code=404)

    siblings = (
        db.execute(
            select(models.Unit)
            .where(
                models.Unit.army_id == army.id,
                models.Unit.group_id.is_(target.group_id)
                if target.group_id is None
                else (models.Unit.group_id == target.group_id),
            )
            .order_by(models.Unit.position, models.Unit.id)
        )
        .scalars()
        .all()
    )

    moved = _move_unit_in_sequence(siblings, target.id, normalized_direction)
    if not moved:
        return RedirectResponse(url=f"/armies/{army_id}", status_code=303)

    _resequence_army_units(siblings)
    db.commit()

    return RedirectResponse(url=f"/armies/{army_id}", status_code=303)


# ---------------------------------------------------------------------------
# Unit groups: CRUD + bulk reorder
# ---------------------------------------------------------------------------


def _load_army_for_group_action(
    army_id: int, db: Session, user: models.User
) -> models.Army:
    army = db.get(models.Army, army_id)
    if not army:
        raise HTTPException(status_code=404)
    _ensure_army_edit_access(army, user)
    return army


def _next_group_position(db: Session, army: models.Army) -> int:
    max_position = db.execute(
        select(func.max(models.UnitGroup.position)).where(
            models.UnitGroup.army_id == army.id
        )
    ).scalar()
    return int(max_position) + 1 if max_position is not None else 0


@router.post("/{army_id}/groups")
def create_unit_group(
    army_id: int,
    request: Request,
    name: str = Form(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = _load_army_for_group_action(army_id, db, current_user)
    cleaned = (name or "").strip()
    if not cleaned:
        raise HTTPException(status_code=400, detail="Nazwa grupy nie może być pusta")
    cleaned = cleaned[:120]

    group = models.UnitGroup(
        army_id=army.id,
        name=cleaned,
        position=_next_group_position(db, army),
        collapsed=False,
    )
    db.add(group)
    db.commit()
    db.refresh(group)

    if "application/json" in (request.headers.get("accept") or ""):
        return JSONResponse(
            {
                "ok": True,
                "group": {
                    "id": group.id,
                    "name": group.name,
                    "position": group.position,
                    "collapsed": group.collapsed,
                },
            }
        )
    return RedirectResponse(url=f"/armies/{army_id}", status_code=303)


@router.post("/{army_id}/groups/{group_id}/rename")
def rename_unit_group(
    army_id: int,
    group_id: int,
    request: Request,
    name: str = Form(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = _load_army_for_group_action(army_id, db, current_user)
    group = db.get(models.UnitGroup, group_id)
    if not group or group.army_id != army.id:
        raise HTTPException(status_code=404)
    cleaned = (name or "").strip()
    if not cleaned:
        raise HTTPException(status_code=400, detail="Nazwa grupy nie może być pusta")
    group.name = cleaned[:120]
    db.commit()

    if "application/json" in (request.headers.get("accept") or ""):
        return JSONResponse({"ok": True, "name": group.name})
    return RedirectResponse(url=f"/armies/{army_id}", status_code=303)


@router.post("/{army_id}/groups/{group_id}/delete")
def delete_unit_group(
    army_id: int,
    group_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = _load_army_for_group_action(army_id, db, current_user)
    group = db.get(models.UnitGroup, group_id)
    if not group or group.army_id != army.id:
        raise HTTPException(status_code=404)

    # Push units from the deleted group to the "ungrouped" bucket, preserving
    # order by appending them after existing ungrouped units.
    ungrouped = (
        db.execute(
            select(models.Unit)
            .where(
                models.Unit.army_id == army.id,
                models.Unit.group_id.is_(None),
            )
            .order_by(models.Unit.position, models.Unit.id)
        )
        .scalars()
        .all()
    )
    from_deleted = sorted(
        list(group.units), key=lambda u: (u.position, u.id)
    )
    for unit in from_deleted:
        unit.group_id = None
    combined = ungrouped + from_deleted
    _resequence_army_units(combined)

    db.delete(group)
    db.flush()

    remaining_groups = (
        db.execute(
            select(models.UnitGroup)
            .where(models.UnitGroup.army_id == army.id)
            .order_by(models.UnitGroup.position, models.UnitGroup.id)
        )
        .scalars()
        .all()
    )
    for index, grp in enumerate(remaining_groups):
        grp.position = index
    db.commit()

    if "application/json" in (request.headers.get("accept") or ""):
        return JSONResponse({"ok": True})
    return RedirectResponse(url=f"/armies/{army_id}", status_code=303)


@router.post("/{army_id}/groups/{group_id}/toggle")
def toggle_unit_group(
    army_id: int,
    group_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = _load_army_for_group_action(army_id, db, current_user)
    group = db.get(models.UnitGroup, group_id)
    if not group or group.army_id != army.id:
        raise HTTPException(status_code=404)
    group.collapsed = not group.collapsed
    db.commit()
    return JSONResponse({"ok": True, "collapsed": group.collapsed})


@router.post("/{army_id}/reorder")
def reorder_army_units(
    army_id: int,
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = _load_army_for_group_action(army_id, db, current_user)

    groups_payload = payload.get("groups") or []
    group_order = payload.get("group_order") or []
    if not isinstance(groups_payload, list) or not isinstance(group_order, list):
        raise HTTPException(status_code=400, detail="Nieprawidłowy format danych")

    all_units = (
        db.execute(
            select(models.Unit).where(models.Unit.army_id == army.id)
        )
        .scalars()
        .all()
    )
    all_groups = (
        db.execute(
            select(models.UnitGroup).where(models.UnitGroup.army_id == army.id)
        )
        .scalars()
        .all()
    )
    units_by_id = {u.id: u for u in all_units}
    groups_by_id = {g.id: g for g in all_groups}

    # Validate: every unit exactly once, every bucket id valid (or null).
    seen_units: set[int] = set()
    for bucket in groups_payload:
        if not isinstance(bucket, dict):
            raise HTTPException(status_code=400, detail="Nieprawidłowy bucket")
        raw_gid = bucket.get("id")
        if raw_gid is not None:
            if not isinstance(raw_gid, int) or raw_gid not in groups_by_id:
                raise HTTPException(status_code=400, detail="Nieznana grupa")
        unit_ids = bucket.get("unit_ids") or []
        if not isinstance(unit_ids, list):
            raise HTTPException(status_code=400, detail="unit_ids musi być listą")
        for uid in unit_ids:
            if not isinstance(uid, int) or uid not in units_by_id:
                raise HTTPException(status_code=400, detail=f"Nieznana jednostka {uid}")
            if uid in seen_units:
                raise HTTPException(status_code=400, detail=f"Duplikat jednostki {uid}")
            seen_units.add(uid)

    if seen_units != set(units_by_id.keys()):
        raise HTTPException(
            status_code=400,
            detail="Lista jednostek musi obejmować dokładnie wszystkie jednostki armii",
        )

    # Validate group_order: must cover every group at least; null allowed.
    seen_groups: set[int] = set()
    for raw_gid in group_order:
        if raw_gid is None:
            continue
        if not isinstance(raw_gid, int) or raw_gid not in groups_by_id:
            raise HTTPException(status_code=400, detail="Nieznana grupa w kolejności")
        if raw_gid in seen_groups:
            raise HTTPException(status_code=400, detail="Duplikat grupy w kolejności")
        seen_groups.add(raw_gid)
    if seen_groups != set(groups_by_id.keys()):
        raise HTTPException(
            status_code=400,
            detail="Kolejność grup musi obejmować wszystkie grupy",
        )

    # Apply: unit group + position (ciągły indeks wewnątrz bucketu).
    for bucket in groups_payload:
        raw_gid = bucket.get("id")
        unit_ids = bucket.get("unit_ids") or []
        for index, uid in enumerate(unit_ids):
            unit = units_by_id[uid]
            unit.group_id = raw_gid
            unit.position = index

    # Apply: group positions (skip nulls).
    position_counter = 0
    for raw_gid in group_order:
        if raw_gid is None:
            continue
        groups_by_id[raw_gid].position = position_counter
        position_counter += 1

    db.commit()
    return JSONResponse({"ok": True})


@router.get("/{army_id}/units/{unit_id}/edit", response_class=HTMLResponse)
def edit_unit_form(
    army_id: int,
    unit_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user(optional=True)),
):
    if not current_user:
        return RedirectResponse(url="/auth/login", status_code=303)
    army = db.get(models.Army, army_id)
    unit = (
        db.execute(
            select(models.Unit)
            .where(models.Unit.id == unit_id)
            .options(
                selectinload(models.Unit.weapon_links).selectinload(
                    models.UnitWeapon.weapon
                ),
                selectinload(models.Unit.default_weapon),
                selectinload(models.Unit.abilities).selectinload(
                    models.UnitAbility.ability
                ),
            )
        )
        .scalars()
        .one_or_none()
    )
    if not army or unit is None or unit.army_id != army.id:
        raise HTTPException(status_code=404)
    _ensure_army_edit_access(army, current_user)
    weapon_collection = _armory_weapons(db, army.armory)
    weapons = weapon_collection.items
    weapon_tree = _weapon_tree_payload(weapons)

    weapon_choices = []
    for weapon in weapons:
        range_value = costs.normalize_range_value(weapon.effective_range)
        category = "ranged" if range_value > 0 else "melee"
        weapon_choices.append(
            {
                "id": weapon.id,
                "name": weapon.effective_name,
                "range_value": range_value,
                "category": category,
            }
        )

    active_definitions = ability_registry.definition_payload(db, "active")
    aura_definitions = ability_registry.definition_payload(db, "aura")

    return templates.TemplateResponse(
        "unit_form.html",
        {
            "request": request,
            "user": current_user,
            "army": army,
            "unit": unit,
            "weapons": weapons,
            "weapon_choices": weapon_choices,
            "weapon_tree": weapon_tree,
            "weapon_payload": _unit_weapon_payload(unit),
            "passive_definitions": passive_definitions_for_army(army),
            "passive_selected": _passive_payload(unit),
            "active_definitions": active_definitions,
            "active_selected": ability_registry.unit_ability_payload(unit, "active"),
            "aura_definitions": aura_definitions,
            "aura_selected": ability_registry.unit_ability_payload(unit, "aura"),
            "error": None,
        },
    )


@router.post("/{army_id}/units/{unit_id}/edit")
def update_unit(
    army_id: int,
    unit_id: int,
    name: str = Form(...),
    quality: int = Form(...),
    defense: int = Form(...),
    toughness: int = Form(...),
    typical_models: int = Form(1),
    base_size: str = Form(costs.DEFAULT_BASE_SIZE),
    weapons: str | None = Form(None),
    passive_abilities: str | None = Form(None),
    active_abilities: str | None = Form(None),
    aura_abilities: str | None = Form(None),
    submit_action: str = Form("save"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    unit = db.get(models.Unit, unit_id)
    if not army or not unit or unit.army_id != army.id:
        raise HTTPException(status_code=404)
    _ensure_army_edit_access(army, current_user)

    weapon_entries = _parse_weapon_payload(db, army.armory, weapons)
    passive_items = _parse_selection_payload(passive_abilities)
    active_items = _parse_selection_payload(active_abilities)
    aura_items = _parse_selection_payload(aura_abilities)

    normalized_action = (submit_action or "save").strip().lower()
    if normalized_action == "new":
        new_unit = models.Unit(
            army=army,
            owner_id=army.owner_id if army.owner_id is not None else current_user.id,
        )
        max_position = (
            db.execute(
                select(func.max(models.Unit.position)).where(models.Unit.army_id == army.id)
            ).scalar_one_or_none()
            or -1
        )
        new_unit.position = max_position + 1
        _apply_unit_form_data(
            new_unit,
            name=name,
            quality=quality,
            defense=defense,
            toughness=toughness,
            typical_models=typical_models,
            base_size=base_size,
            passive_items=passive_items,
            active_items=active_items,
            aura_items=aura_items,
            weapon_entries=weapon_entries,
            db=db,
        )
        db.add(new_unit)
    else:
        _apply_unit_form_data(
            unit,
            name=name,
            quality=quality,
            defense=defense,
            toughness=toughness,
            typical_models=typical_models,
            base_size=base_size,
            passive_items=passive_items,
            active_items=active_items,
            aura_items=aura_items,
            weapon_entries=weapon_entries,
            db=db,
        )

    db.commit()
    return RedirectResponse(url=f"/armies/{army_id}", status_code=303)


@router.post("/{army_id}/units/{unit_id}/delete")
def delete_unit(
    army_id: int,
    unit_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    unit = db.get(models.Unit, unit_id)
    if not army or not unit or unit.army_id != army.id:
        raise HTTPException(status_code=404)
    _ensure_army_edit_access(army, current_user)
    removed_position = unit.position or 0
    db.delete(unit)
    db.flush()
    db.execute(
        update(models.Unit)
        .where(
            models.Unit.army_id == army.id,
            models.Unit.position > removed_position,
        )
        .values(position=models.Unit.position - 1)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return RedirectResponse(url=f"/armies/{army_id}", status_code=303)
def _switch_army_armory(
    db: Session, army: models.Army, new_armory: models.Armory
) -> None:
    if army.armory_id == new_armory.id:
        army.armory = new_armory
        return

    detailed_army = _load_army_detail(db, army.id)
    if detailed_army is None:
        raise HTTPException(status_code=404)

    old_armory = detailed_army.armory
    if old_armory.id == new_armory.id:
        detailed_army.armory = new_armory
        return

    utils.ensure_armory_variant_sync(db, old_armory)
    utils.ensure_armory_variant_sync(db, new_armory)

    old_weapons = (
        db.execute(
            select(models.Weapon)
            .where(
                models.Weapon.armory_id == old_armory.id,
                models.Weapon.army_id.is_(None),
            )
            .options(selectinload(models.Weapon.parent))
        )
        .scalars()
        .all()
    )
    new_weapons = (
        db.execute(
            select(models.Weapon)
            .where(
                models.Weapon.armory_id == new_armory.id,
                models.Weapon.army_id.is_(None),
            )
            .options(selectinload(models.Weapon.parent))
        )
        .scalars()
        .all()
    )

    old_global_weapon_ids = {weapon.id for weapon in old_weapons}

    new_by_parent: dict[int, models.Weapon] = {}
    new_by_name: dict[str, models.Weapon] = {}
    for weapon in new_weapons:
        if weapon.parent_id and weapon.parent_id not in new_by_parent:
            new_by_parent[weapon.parent_id] = weapon
        name_key = _normalized_weapon_name(weapon.effective_name)
        if name_key and name_key not in new_by_name:
            new_by_name[name_key] = weapon

    weapon_map: dict[int, models.Weapon] = {}
    for weapon in old_weapons:
        mapped: models.Weapon | None = None
        if weapon.parent_id and weapon.parent_id in new_by_parent:
            mapped = new_by_parent[weapon.parent_id]
        if mapped is None:
            name_key = _normalized_weapon_name(weapon.effective_name)
            if name_key and name_key in new_by_name:
                mapped = new_by_name[name_key]
        if mapped:
            weapon_map[weapon.id] = mapped

    def _coerce_int(value: object) -> int:
        try:
            return int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            try:
                return int(float(value))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return 0

    for unit in list(getattr(detailed_army, "units", []) or []):
        default_id = getattr(unit, "default_weapon_id", None)
        if default_id and default_id in weapon_map:
            mapped_weapon = weapon_map[default_id]
            unit.default_weapon = mapped_weapon
            unit.default_weapon_id = mapped_weapon.id
        elif default_id in old_global_weapon_ids:
            unit.default_weapon = None
            unit.default_weapon_id = None

        if unit.default_weapon and unit.default_weapon.army_id == detailed_army.id:
            unit.default_weapon.armory = new_armory
        elif unit.default_weapon and unit.default_weapon.armory_id == old_armory.id:
            mapped_weapon = weapon_map.get(unit.default_weapon.id)
            if mapped_weapon:
                unit.default_weapon = mapped_weapon
                unit.default_weapon_id = mapped_weapon.id
            elif unit.default_weapon.id in old_global_weapon_ids:
                unit.default_weapon = None
                unit.default_weapon_id = None

        updated_links: list[models.UnitWeapon] = []
        for link in list(getattr(unit, "weapon_links", []) or []):
            weapon = link.weapon
            if weapon is None:
                db.delete(link)
                continue
            if weapon.army_id == detailed_army.id:
                weapon.armory = new_armory
                link.weapon_id = weapon.id
                updated_links.append(link)
                continue
            if weapon.armory_id == new_armory.id:
                link.weapon_id = weapon.id
                updated_links.append(link)
                continue
            if weapon.armory_id == old_armory.id:
                mapped_weapon = weapon_map.get(weapon.id)
                if mapped_weapon:
                    if mapped_weapon.id != weapon.id:
                        link.weapon = mapped_weapon
                    link.weapon_id = mapped_weapon.id
                    updated_links.append(link)
                else:
                    db.delete(link)
                continue
            link.weapon_id = weapon.id
            updated_links.append(link)

        unit.weapon_links = updated_links

        default_links: list[models.UnitWeapon] = []
        primary_link: models.UnitWeapon | None = None
        for link in unit.weapon_links:
            count_value = getattr(link, "default_count", 0)
            try:
                count_value = int(count_value)
            except (TypeError, ValueError):
                count_value = 0
            if count_value < 0:
                count_value = 0
            link.default_count = count_value
            if not link.is_default and count_value > 0:
                link.is_default = True
            if not link.is_default or count_value <= 0:
                link.is_primary = False
                continue
            default_links.append(link)
            if link.is_primary and primary_link is None:
                primary_link = link

        if primary_link is None and default_links:
            primary_link = default_links[0]

        for index, link in enumerate(unit.weapon_links):
            link.position = index
            if link in default_links:
                link.is_primary = link is primary_link
            else:
                link.is_primary = False

        if primary_link and primary_link.weapon is not None:
            unit.default_weapon = primary_link.weapon
            unit.default_weapon_id = getattr(primary_link.weapon, "id", None)
        elif unit.default_weapon and unit.default_weapon.id in old_global_weapon_ids:
            unit.default_weapon = None
            unit.default_weapon_id = None

    for weapon in list(getattr(detailed_army, "weapons", []) or []):
        weapon.armory = new_armory

    for spell in list(getattr(detailed_army, "spells", []) or []):
        weapon = spell.weapon
        if weapon is None:
            continue
        if weapon.army_id == detailed_army.id:
            weapon.armory = new_armory
            continue
        if weapon.armory_id == new_armory.id:
            continue
        if weapon.armory_id == old_armory.id:
            mapped_weapon = weapon_map.get(weapon.id)
            if mapped_weapon:
                spell.weapon = mapped_weapon
                spell.weapon_id = mapped_weapon.id
            elif weapon.id in old_global_weapon_ids:
                spell.weapon = None
                spell.weapon_id = None

    roster_units = (
        db.execute(
            select(models.RosterUnit)
            .join(models.Roster)
            .where(models.Roster.army_id == detailed_army.id)
        )
        .scalars()
        .all()
    )

    for roster_unit in roster_units:
        payload_text = roster_unit.extra_weapons_json
        if not payload_text:
            continue
        try:
            payload = json.loads(payload_text)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        weapons_section = payload.get("weapons")
        if not isinstance(weapons_section, dict):
            continue
        updated_section: dict[str, object] = {}
        changed = False
        for key, value in weapons_section.items():
            key_str = str(key)
            try:
                weapon_id = int(key_str)
            except (TypeError, ValueError):
                updated_section[key_str] = value
                continue
            if weapon_id in weapon_map:
                mapped_weapon = weapon_map[weapon_id]
                mapped_key = str(mapped_weapon.id)
                if mapped_key in updated_section:
                    merged_value = _coerce_int(updated_section[mapped_key]) + _coerce_int(value)
                    if merged_value != updated_section[mapped_key]:
                        changed = True
                    updated_section[mapped_key] = merged_value
                else:
                    updated_section[mapped_key] = value
                    if mapped_key != key_str:
                        changed = True
                continue
            if weapon_id in old_global_weapon_ids:
                if _coerce_int(value) != 0:
                    changed = True
                continue
            updated_section[key_str] = value
        if changed or len(updated_section) != len(weapons_section):
            payload["weapons"] = updated_section
            roster_unit.extra_weapons_json = json.dumps(payload, ensure_ascii=False)

    detailed_army.armory = new_armory


def _render_army_edit(
    request: Request,
    db: Session,
    army: models.Army,
    current_user: models.User,
    *,
    error: str | None = None,
    selected_armory_id: int | None = None,
) -> HTMLResponse:
    can_edit = _army_can_edit(army, current_user)
    can_delete = False
    if can_edit:
        has_rosters = db.execute(
            select(models.Roster.id).where(models.Roster.army_id == army.id)
        ).first()
        can_delete = not bool(has_rosters)

    weapon_collection = _armory_weapons(db, army.armory)
    weapons = weapon_collection.items
    weapon_tree = _weapon_tree_payload(weapons)
    weapon_choices = []
    for weapon in weapons:
        range_value = costs.normalize_range_value(weapon.effective_range)
        category = "ranged" if range_value > 0 else "melee"
        weapon_choices.append(
            {
                "id": weapon.id,
                "name": weapon.effective_name,
                "range_value": range_value,
                "category": category,
            }
        )

    available_armories = _available_armories(db, current_user) if can_edit else []
    active_definitions = ability_registry.definition_payload(db, "active")
    aura_definitions = ability_registry.definition_payload(db, "aura")

    units = []
    units_by_id: dict[int, dict] = {}
    for unit in army.units:
        passive_items = [item for item in _passive_payload(unit) if item]
        active_items = ability_registry.unit_ability_payload(unit, "active")
        aura_items = ability_registry.unit_ability_payload(unit, "aura")
        loadout = unit.default_weapon_loadout
        weapon_summary = ", ".join(
            f"{weapon.effective_name} x{count}" if count > 1 else weapon.effective_name
            for weapon, count in loadout
        )
        if not weapon_summary:
            weapon_summary = "-"
        cost_per_model = costs.unit_total_cost(unit)
        typical_models = unit.typical_model_count
        unit_entry = {
            "instance": unit,
            "cost": costs.unit_typical_total_cost(
                unit,
                typical_models,
                per_model=cost_per_model,
            ),
            "cost_per_model": cost_per_model,
            "typical_models": typical_models,
            "passive_items": passive_items,
            "active_items": active_items,
            "aura_items": aura_items,
            "weapon_summary": weapon_summary,
        }
        units.append(unit_entry)
        units_by_id[unit.id] = unit_entry

    unit_groups = [
        {
            "group": group,
            "units": [units_by_id[u.id] for u in group_units if u.id in units_by_id],
        }
        for group, group_units in _group_units_by_group(
            list(army.unit_groups), list(army.units)
        )
    ]

    if selected_armory_id is None:
        selected_armory_id = army.armory_id

    army_rule_entries = army_rule_service.parse_rules(army.passive_rules)

    return templates.TemplateResponse(
        "army_edit.html",
        {
            "request": request,
            "user": current_user,
            "army": army,
            "units": units,
            "unit_groups": unit_groups,
            "weapons": weapons,
            "weapon_tree": weapon_tree,
            "weapon_choices": weapon_choices,
            "armories": available_armories,
            "selected_armory_id": selected_armory_id,
            "error": error,
            "can_edit": can_edit,
            "can_delete": can_delete,
            "passive_definitions": passive_definitions_for_army(army),
            "active_definitions": active_definitions,
            "aura_definitions": aura_definitions,
            "army_rules": army_rule_entries,
        },
    )


def _army_rules_context(
    request: Request,
    army: models.Army,
    current_user: models.User,
) -> dict[str, object]:
    rules = army_rule_service.parse_rules(army.passive_rules)
    return {
        "request": request,
        "user": current_user,
        "army": army,
        "rules": rules,
        "passive_definitions": passive_definitions_for_army(None),
    }


@router.get("/{army_id}", response_class=HTMLResponse)
def view_army(
    army_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user(optional=True)),
):
    if not current_user:
        return RedirectResponse(url="/auth/login", status_code=303)
    army = _load_army_detail(db, army_id)
    if army is None:
        raise HTTPException(status_code=404)
    _ensure_army_view_access(army, current_user)
    return _render_army_edit(request, db, army, current_user)


@router.post("/{army_id}/update")
def update_army(
    army_id: int,
    request: Request,
    name: str = Form(...),
    armory_id: str | None = Form(None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    if not army:
        raise HTTPException(status_code=404)
    _ensure_army_edit_access(army, current_user)

    cleaned_name = name.strip()
    if not cleaned_name:
        cleaned_name = army.name

    error_message: str | None = None
    selected_armory_id: int | None = None
    target_armory: models.Armory | None = None

    armory_value = (armory_id or "").strip()
    if armory_value:
        try:
            parsed_armory_id = int(armory_value)
        except (TypeError, ValueError):
            error_message = "Nieprawidłowa zbrojownia."
        else:
            target_armory = db.get(models.Armory, parsed_armory_id)
            if not target_armory:
                error_message = "Wybrana zbrojownia nie istnieje."
            else:
                try:
                    _ensure_armory_access(target_armory, current_user)
                except HTTPException as exc:
                    if exc.status_code == 403:
                        error_message = exc.detail or "Brak dostępu do zbrojowni."
                    else:
                        raise
            selected_armory_id = parsed_armory_id
    else:
        selected_armory_id = army.armory_id

    if target_armory and error_message is None:
        if army.owner_id is None and target_armory.owner_id is not None:
            error_message = "Globalna armia wymaga globalnej zbrojowni."

    if error_message:
        army.name = cleaned_name
        detailed_army = _load_army_detail(db, army.id) or army
        return _render_army_edit(
            request,
            db,
            detailed_army,
            current_user,
            error=error_message,
            selected_armory_id=selected_armory_id or army.armory_id,
        )

    army.name = cleaned_name
    if target_armory and target_armory.id != army.armory_id:
        _switch_army_armory(db, army, target_armory)

    db.commit()
    return RedirectResponse(url=f"/armies/{army.id}", status_code=303)


@router.get("/{army_id}/rules", response_class=HTMLResponse)
def edit_army_rules(
    army_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    if not army:
        raise HTTPException(status_code=404)
    _ensure_army_edit_access(army, current_user)
    return templates.TemplateResponse(
        "army_rules.html",
        _army_rules_context(request, army, current_user),
    )


@router.post("/{army_id}/rules")
def update_army_rules(
    army_id: int,
    request: Request,
    rules: str = Form("[]"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    army = db.get(models.Army, army_id)
    if not army:
        raise HTTPException(status_code=404)
    _ensure_army_edit_access(army, current_user)

    selected_rules = _parse_selection_payload(rules)
    serialized_rules = army_rule_service.serialize_rules(selected_rules) or None
    army.passive_rules = serialized_rules
    db.commit()
    return RedirectResponse(url=f"/armies/{army.id}", status_code=303)
