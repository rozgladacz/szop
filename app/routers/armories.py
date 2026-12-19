from __future__ import annotations

import logging
import math
from typing import Iterable

import json
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from ..templating import Jinja2Templates
from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session, selectinload

from .. import models
from ..data import abilities as ability_catalog
from ..db import get_db
from ..paths import TEMPLATES_DIR
from ..security import get_current_user
from ..services import costs, utils

router = APIRouter(prefix="/armories", tags=["armories"])
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

logger = logging.getLogger(__name__)

OVERRIDABLE_FIELDS = ("name", "range", "attacks", "ap", "tags", "notes")

WEAPON_DEFINITIONS = ability_catalog.definitions_by_type("weapon")
WEAPON_DEFINITION_MAP = {definition.slug: definition for definition in WEAPON_DEFINITIONS}
WEAPON_DEFINITION_PAYLOAD = [ability_catalog.to_dict(definition) for definition in WEAPON_DEFINITIONS]
WEAPON_SYNONYMS = {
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

RANGE_OPTIONS = []
for value in sorted(costs.RANGE_TABLE.keys()):
    label = "Wręcz" if value == 0 else f"{value}\""
    RANGE_OPTIONS.append({"value": str(value), "label": label})



def _ensure_armory_view_access(armory: models.Armory, user: models.User) -> None:
    if user.is_admin:
        return
    if armory.owner_id not in (None, user.id):
        raise HTTPException(status_code=403, detail="Brak dostępu do zbrojowni")


def _ensure_armory_edit_access(armory: models.Armory, user: models.User) -> None:
    if user.is_admin:
        return
    if armory.owner_id != user.id:
        raise HTTPException(status_code=403, detail="Brak uprawnień do edycji zbrojowni")


def _get_armory(db: Session, armory_id: int) -> models.Armory:
    armory = db.get(models.Armory, armory_id)
    if not armory:
        raise HTTPException(status_code=404)
    return armory


def _parse_bool(value: str | None) -> bool:
    if value is None:
        return False
    return value.lower() in {"1", "true", "on", "yes"}


def _parse_optional_float(value: str | None) -> float | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return float(text.replace(",", "."))
    except ValueError as exc:  # pragma: no cover - validation branch
        raise ValueError("Nieprawidłowa wartość liczby ataków") from exc


def _parse_optional_int(value: str | None) -> int | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError as exc:  # pragma: no cover - validation branch
        raise ValueError("Nieprawidłowa wartość Siły") from exc


def _trait_base_and_value(trait: str) -> tuple[str, str]:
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


def _weapon_tags_payload(tags_text: str | None) -> list[dict]:
    payload: list[dict] = []
    if not tags_text:
        return payload
    traits = costs.split_traits(tags_text)
    for trait in traits:
        base, value = _trait_base_and_value(trait)
        slug = WEAPON_SYNONYMS.get(base, base.replace(" ", "_"))
        definition = WEAPON_DEFINITION_MAP.get(slug)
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


def _serialize_weapon_tags(items: list[dict]) -> str:
    entries: list[str] = []
    for item in items or []:
        slug = item.get("slug")
        raw = (item.get("raw") or "").strip()
        value = item.get("value")
        definition = WEAPON_DEFINITION_MAP.get(slug or "") if slug != "__custom__" else None
        if definition:
            value_text = str(value).strip() if value is not None else ""
            if definition.value_label and not value_text:
                entries.append(definition.display_name())
            else:
                entries.append(ability_catalog.display_with_value(definition, value_text))
        elif raw:
            entries.append(raw)
    return ", ".join(entries)


def _parse_ability_payload(text: str | None) -> list[dict]:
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
            }
        )
    return result

def _armory_weapons(db: Session, armory: models.Armory) -> utils.ArmoryWeaponCollection:
    return utils.load_armory_weapons(db, armory)


def _update_weapon_cost(weapon: models.Weapon) -> bool:
    if weapon.parent and not weapon.has_overrides():
        if weapon.cached_cost is not None:
            weapon.cached_cost = None
            return True
        return False
    recalculated = costs.weapon_cost(weapon, use_cached=False)
    if weapon.cached_cost is None or not math.isclose(
        weapon.cached_cost, recalculated, rel_tol=1e-9, abs_tol=1e-9
    ):
        weapon.cached_cost = recalculated
        return True
    return False


def _resolve_local_parent_for_variant(
    db: Session,
    armory: models.Armory,
    weapon: models.Weapon,
    exclude_weapon_id: int | None = None,
) -> models.Weapon:
    if weapon.armory_id == armory.id:
        return weapon

    visited: set[int] = set()
    current: models.Weapon | None = weapon
    while current is not None:
        current_id = getattr(current, "id", None)
        if current_id is None or current_id in visited:
            break
        visited.add(current_id)

        stmt = (
            select(models.Weapon)
            .where(
                models.Weapon.armory_id == armory.id,
                models.Weapon.army_id.is_(None),
                models.Weapon.parent_id == current_id,
            )
        )
        if exclude_weapon_id is not None:
            stmt = stmt.where(models.Weapon.id != exclude_weapon_id)
        local_candidate = (
            db.execute(stmt.order_by(models.Weapon.id.asc()))
            .scalars()
            .first()
        )
        if local_candidate is not None and utils.is_armory_catalog_weapon(local_candidate):
            return local_candidate

        current = current.parent

    return weapon


def _refresh_costs(db: Session, weapons: Iterable[models.Weapon]) -> None:
    updated = False
    for weapon in weapons:
        if _update_weapon_cost(weapon):
            updated = True
    if updated:
        db.flush()

def _render_armory_detail(
    *,
    request: Request,
    db: Session,
    armory: models.Armory,
    current_user: models.User,
    error: str | None = None,
    warning: str | None = None,
    selected_weapon_id: int | None = None,
) -> HTMLResponse:
    weapon_collection = _armory_weapons(db, armory)
    weapons = list(weapon_collection.items)
    weapon_tree = weapon_collection.payload
    _refresh_costs(db, weapons)

    if selected_weapon_id is not None and not any(w.id == selected_weapon_id for w in weapons):
        warning = (
            f"Broń o ID {selected_weapon_id} nie jest dostępna w aktualnym widoku. "
            "Odśwież stronę lub ponownie wejdź w edycję tej broni, "
            "aby zweryfikować, czy to problem danych czy tylko widoku."
        )
        selected_weapon_id = None

    parent_chain = _parent_chain(armory)
    can_edit = current_user.is_admin or armory.owner_id == current_user.id
    can_delete = can_edit and not armory.variants and not armory.armies

    weapon_rows = []
    for weapon in weapons:
        overrides = {field: getattr(weapon, field) is not None for field in OVERRIDABLE_FIELDS}
        cached_cost = weapon.effective_cached_cost
        if cached_cost is None:
            cached_cost = costs.weapon_cost(weapon)
        weapon_rows.append(
            {
                "instance": weapon,
                "overrides": overrides,
                "cost": cached_cost,
                "abilities": _weapon_tags_payload(weapon.effective_tags),
            }
        )

    weapon_tree = _weapon_tree_payload(weapon_rows)

    db.commit()

    return templates.TemplateResponse(
        "armory_detail.html",
        {
            "request": request,
            "user": current_user,
            "armory": armory,
            "weapons": weapon_rows,
            "weapon_tree": weapon_tree,
            "can_edit": can_edit,
            "can_delete": can_delete,
            "parent_chain": list(reversed(parent_chain)),
            "parent_options": _eligible_new_parents(db, armory, current_user) if can_edit else [],
            "form_values": _weapon_form_values(None),
            "error": error,
            "warning": warning,
            "selected_weapon_id": selected_weapon_id,
        },
    )


def _weapon_form_values(weapon: models.Weapon | None) -> dict:
    if not weapon:

        return {
            "name": "",
            "range": "",
            "attacks": "1",
            "ap": "0",
            "tags": "",
            "notes": "",
            "abilities": [],
        }
    return {
        "name": weapon.effective_name,
        "range": weapon.effective_range,
        "attacks": str(weapon.display_attacks),
        "ap": str(weapon.effective_ap),
        "tags": weapon.effective_tags or "",
        "notes": weapon.effective_notes or "",
        "abilities": _weapon_tags_payload(weapon.effective_tags),

    }


def _weapon_tree_payload(weapon_rows: Iterable[dict]) -> list[dict]:
    node_map: dict[int, dict] = {}
    roots: list[dict] = []

    for index, entry in enumerate(weapon_rows):
        weapon = entry.get("instance")
        if not weapon or weapon.id is None:
            continue
        ability_payload = list(entry.get("abilities") or [])
        overrides = dict(entry.get("overrides") or {})
        cost_value = entry.get("cost")
        cost_float = float(cost_value) if cost_value is not None else 0.0
        range_text = weapon.effective_range or ""
        ability_labels = [
            ability.get("label")
            or ability.get("raw")
            or ability.get("slug")
            or ""
            for ability in ability_payload
        ]
        ability_descriptions = [
            ability.get("description") or ability.get("raw") or ""
            for ability in ability_payload
        ]
        parent_name = weapon.parent.effective_name if weapon.parent else None
        node_map[weapon.id] = {
            "id": weapon.id,
            "parent_id": weapon.parent_id,
            "name": weapon.effective_name,
            "name_sort": (weapon.effective_name or "").casefold(),
            "range": range_text,
            "range_value": costs.normalize_range_value(range_text),
            "attacks": weapon.display_attacks,
            "attacks_value": float(weapon.effective_attacks),
            "ap": weapon.effective_ap,
            "abilities": ability_payload,
            "abilities_sort": " ".join(ability_labels).casefold(),
            "cost": cost_float,
            "cost_display": f"{cost_float:.2f}",
            "overrides": overrides,
            "has_parent": weapon.parent_id is not None,
            "parent_name": parent_name,
            "children": [],
            "level": 0,
            "default_order": index,
            "search_source": " ".join(
                part
                for part in (
                    weapon.effective_name,
                    range_text,
                    str(weapon.display_attacks),
                    str(weapon.effective_ap),
                    parent_name,
                    " ".join(ability_labels),
                    " ".join(ability_descriptions),
                )
                if part
            ),
            "edit_url": f"/armories/{weapon.armory_id}/weapons/{weapon.id}/edit",
            "delete_url": f"/armories/{weapon.armory_id}/weapons/{weapon.id}/delete",
        }

    source_node_map: dict[int, dict] = {}

    for entry in weapon_rows:
        weapon = entry.get("instance")
        if not weapon or weapon.id is None:
            continue
        node = node_map.get(weapon.id)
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

    for entry in weapon_rows:
        weapon = entry.get("instance")
        if not weapon or weapon.id is None:
            continue
        node = node_map.get(weapon.id)
        if not node:
            continue
        parent_id = weapon.parent_id
        if parent_id and parent_id in node_map:
            node_map[parent_id]["children"].append(node)
        else:
            local_parent: dict | None = None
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
                local_parent.setdefault("children", []).append(node)
            else:
                roots.append(node)

    def _finalize(nodes: list[dict], level: int = 0) -> None:
        nodes.sort(key=lambda item: item.get("name_sort", ""))
        for position, node in enumerate(nodes):
            node["level"] = level
            node["default_order"] = position
            _finalize(node.get("children", []), level + 1)

    _finalize(roots, 0)
    return roots


def _armory_ancestor_chain(armory: models.Armory) -> list[models.Armory]:
    return [armory] + _parent_chain(armory)


def _sort_weapon_nodes(nodes: list[dict]) -> None:
    nodes.sort(key=lambda x: (x["name"] or "").casefold())
    for n in nodes:
        _sort_weapon_nodes(n["children"])


def _build_weapon_tree_options_for_chain(
    db: Session,
    chain: list[models.Armory],
    current_armory: models.Armory,
    excluded_ids: set[int],
) -> list[dict]:
    options: list[dict] = []
    for arm in chain:
        weapons = (
            db.execute(
                select(models.Weapon)
                .where(
                    models.Weapon.armory_id == arm.id,
                    models.Weapon.army_id.is_(None),
                )
                .options(
                    selectinload(models.Weapon.parent).selectinload(
                        models.Weapon.parent
                    )
                )
            )
            .scalars()
            .all()
        )

        node_map: dict[int, dict] = {}
        for w in weapons:
            if not utils.is_armory_catalog_weapon(w):
                continue
            if arm.id == current_armory.id and w.id in excluded_ids:
                continue
            node_map[w.id] = {
                "id": w.id,
                "name": w.effective_name or "",
                "children": [],
            }

        source_node_map: dict[int, dict] = {}
        for w in weapons:
            node = node_map.get(w.id)
            if not node:
                continue
            parent = w.parent
            if parent and parent.id is not None and parent.armory_id != w.armory_id:
                visited: set[int] = set()
                current = parent
                while current is not None:
                    sid = getattr(current, "id", None)
                    if sid is None or sid in visited:
                        break
                    visited.add(sid)
                    source_node_map.setdefault(sid, node)
                    current = getattr(current, "parent", None)

        roots: list[dict] = []
        for w in weapons:
            node = node_map.get(w.id)
            if not node:
                continue
            parent_id = w.parent_id
            if parent_id and parent_id in node_map:
                node_map[parent_id]["children"].append(node)
                continue
            local_parent: dict | None = None
            parent = w.parent
            if parent_id and parent is not None:
                visited = set()
                current = parent
                while current is not None:
                    sid = getattr(current, "id", None)
                    if sid is None or sid in visited:
                        break
                    visited.add(sid)
                    candidate = source_node_map.get(sid)
                    if candidate and candidate is not node:
                        local_parent = candidate
                        break
                    current = getattr(current, "parent", None)
            if local_parent is not None:
                local_parent["children"].append(node)
            else:
                roots.append(node)

        _sort_weapon_nodes(roots)
        options.append(
            {
                "armory_id": arm.id,
                "armory_name": arm.name,
                "is_current": arm.id == current_armory.id,
                "weapons": roots,
            }
        )
    return options


def _build_inheritance_options(
    db: Session,
    armory: models.Armory,
    weapon: models.Weapon | None,
) -> list[dict]:
    excluded_ids: set[int] = set()
    if weapon is not None and weapon.id is not None:
        excluded_ids = set(_weapon_chain_ids(db, weapon))
    return _build_weapon_tree_options_for_chain(
        db, _armory_ancestor_chain(armory), armory, excluded_ids
    )


def _armory_descendant_chain(armory: models.Armory) -> list[models.Armory]:
    chain: list[models.Armory] = []
    stack: list[models.Armory] = list(armory.variants)
    while stack:
        variant = stack.pop(0)
        chain.append(variant)
        stack.extend(variant.variants)
    return chain


def _build_import_options(db: Session, armory: models.Armory, user: models.User) -> list[dict]:
    descendants = [
        variant for variant in _armory_descendant_chain(armory)
        if user.is_admin or variant.owner_id in (None, user.id)
    ]
    return _build_weapon_tree_options_for_chain(db, descendants, armory, set())


def _current_inheritance(weapon: models.Weapon | None) -> dict | None:
    if not weapon or not weapon.parent:
        return None
    parent = weapon.parent
    return {
        "armory_id": parent.armory_id,
        "weapon_id": parent.id,
    }


def _materialize_weapon(weapon: models.Weapon) -> None:
    if weapon.parent is None:
        return
    materialized_name = weapon.effective_name
    materialized_range = weapon.effective_range
    materialized_attacks = float(weapon.effective_attacks)
    materialized_ap = int(weapon.effective_ap)
    materialized_tags = weapon.effective_tags
    materialized_notes = weapon.effective_notes
    if weapon.name is None:
        weapon.name = materialized_name
    if weapon.range is None:
        weapon.range = materialized_range
    if weapon.attacks is None:
        weapon.attacks = materialized_attacks
    if weapon.ap is None:
        weapon.ap = materialized_ap
    if weapon.tags is None and materialized_tags is not None:
        weapon.tags = materialized_tags
    if weapon.notes is None and materialized_notes is not None:
        weapon.notes = materialized_notes
    weapon.parent_id = None


def _apply_inheritance_selection(
    db: Session,
    armory: models.Armory,
    weapon: models.Weapon,
    inherit_parent_weapon_id: str,
) -> bool:
    inherit_selected_raw = (inherit_parent_weapon_id or "").strip()
    if inherit_selected_raw == "":
        if weapon.parent is not None:
            _materialize_weapon(weapon)
            return True
        return False
    try:
        selected_id = int(inherit_selected_raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="Nieprawidłowe ID broni-rodzica.")
    if weapon.id is not None and selected_id == weapon.id:
        raise HTTPException(status_code=400, detail="Broń nie może dziedziczyć po samej sobie.")
    selected = db.get(models.Weapon, selected_id)
    if selected is None or not utils.is_armory_catalog_weapon(selected):
        raise HTTPException(status_code=404, detail="Wybrana broń-rodzic nie istnieje.")
    allowed_armory_ids = {arm.id for arm in _armory_ancestor_chain(armory)}
    if selected.armory_id not in allowed_armory_ids:
        raise HTTPException(
            status_code=400,
            detail="Wybrana broń musi pochodzić z łańcucha dziedziczenia zbrojowni.",
        )
    if weapon.parent_id is not None and weapon.parent_id == selected_id:
        return False
    if weapon.id is not None:
        descendant_ids = set(_weapon_chain_ids(db, weapon))
        if selected.id in descendant_ids:
            raise HTTPException(
                status_code=400,
                detail="Wybrana broń jest potomkiem edytowanej broni – powstałby cykl.",
            )
    resolved = _resolve_local_parent_for_variant(
        db, armory, selected, exclude_weapon_id=weapon.id
    )
    if weapon.id is not None and resolved.id == weapon.id:
        raise HTTPException(
            status_code=400,
            detail="Nie można ustawić wybranej broni jako rodzica (cykl lokalny).",
        )
    if resolved.armory_id not in {armory.id, armory.parent_id}:
        raise HTTPException(
            status_code=400,
            detail=(
                "Nie udało się znaleźć lokalnego odpowiednika wybranej broni "
                "w bieżącej zbrojowni lub jej bezpośrednim rodzicu."
            ),
        )
    if weapon.parent_id != resolved.id:
        weapon.parent_id = resolved.id
        _clear_disabled_parent_entry(db, armory.id, resolved.id)
        return True
    return False


def _clear_disabled_parent_entry(
    db: Session, armory_id: int, parent_weapon_id: int
) -> None:
    """Remove any ArmoryDisabledWeapon record blocking an explicitly chosen parent.

    When a user deletes an inherited weapon, ``_disable_inherited_weapon`` records
    the parent so ``ensure_armory_variant_sync`` will not auto-recreate the clone.
    When the user later explicitly chooses that parent (via inheritance, variant,
    or import), the disabled state is no longer meaningful and would otherwise
    cause the newly-created weapon to be deleted on the next page load.
    """
    disabled_entry = db.execute(
        select(models.ArmoryDisabledWeapon).where(
            models.ArmoryDisabledWeapon.armory_id == armory_id,
            models.ArmoryDisabledWeapon.weapon_id == parent_weapon_id,
        )
    ).scalar_one_or_none()
    if disabled_entry is not None:
        db.delete(disabled_entry)


def _weapon_chain_ids(db: Session, weapon: models.Weapon) -> list[int]:
    ids: list[int] = [weapon.id]
    children = (
        db.execute(select(models.Weapon).where(models.Weapon.parent_id == weapon.id))
        .scalars()
        .all()
    )
    for child in children:
        ids.extend(_weapon_chain_ids(db, child))
    return ids


def _delete_weapon_chain(db: Session, weapon: models.Weapon) -> None:
    children = db.execute(
        select(models.Weapon).where(models.Weapon.parent_id == weapon.id)
    ).scalars().all()
    for child in children:
        _delete_weapon_chain(db, child)
    db.delete(weapon)


def _disable_inherited_weapon(db: Session, armory: models.Armory, weapon: models.Weapon) -> None:
    if not weapon.parent_id:
        return

    exists = (
        db.execute(
            select(models.ArmoryDisabledWeapon).where(
                models.ArmoryDisabledWeapon.armory_id == armory.id,
                models.ArmoryDisabledWeapon.weapon_id == weapon.parent_id,
            )
        )
        .scalar_one_or_none()
        is not None
    )
    if exists:
        return

    db.add(
        models.ArmoryDisabledWeapon(
            armory_id=armory.id,
            weapon_id=weapon.parent_id,
        )
    )


def _cleanup_weapon_references(
    db: Session, armory: models.Armory, weapon_ids: set[int]
) -> None:
    if not weapon_ids:
        return

    armory_ids = set(
        db.execute(
            select(models.Weapon.armory_id).where(models.Weapon.id.in_(weapon_ids))
        ).scalars()
    )
    if not armory_ids:
        armory_ids.add(armory.id)

    db.execute(
        delete(models.UnitWeapon).where(models.UnitWeapon.weapon_id.in_(weapon_ids))
    )
    db.execute(
        delete(models.ArmySpell).where(models.ArmySpell.weapon_id.in_(weapon_ids))
    )

    roster_units = (
        db.execute(
            select(models.RosterUnit)
            .join(models.Roster)
            .join(models.Army)
            .where(models.Army.armory_id.in_(armory_ids))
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
            try:
                weapon_id = int(str(key))
            except (TypeError, ValueError):
                updated_section[str(key)] = value
                continue
            if weapon_id in weapon_ids:
                changed = True
                continue
            updated_section[str(key)] = value
        if changed or len(updated_section) != len(weapons_section):
            payload["weapons"] = updated_section
            roster_unit.extra_weapons_json = json.dumps(payload, ensure_ascii=False)


def _parent_chain(armory: models.Armory) -> list[models.Armory]:
    chain: list[models.Armory] = []
    current = armory.parent
    while current is not None:
        chain.append(current)
        current = current.parent
    return chain


def _collect_armory_descendant_ids(armory: models.Armory) -> set[int]:
    return {arm.id for arm in _armory_descendant_chain(armory)}


def _eligible_new_parents(
    db: Session, armory: models.Armory, user: models.User
) -> list[models.Armory]:
    query = select(models.Armory).order_by(models.Armory.name)
    if not user.is_admin:
        query = query.where(
            or_(models.Armory.owner_id == user.id, models.Armory.owner_id.is_(None))
        )
    candidates = db.execute(query).scalars().all()
    excluded = _collect_armory_descendant_ids(armory) | {armory.id}
    return [arm for arm in candidates if arm.id not in excluded]


def _sync_descendant_variants(
    db: Session,
    armory: models.Armory,
    protected_weapon_ids: set[int] | None = None,
    skip_armory_ids: set[int] | None = None,
) -> None:
    stack: list[models.Armory] = list(armory.variants)
    while stack:
        variant = stack.pop()
        if skip_armory_ids and variant.id in skip_armory_ids:
            continue
        utils.ensure_armory_variant_sync(
            db,
            variant,
            protected_weapon_ids=protected_weapon_ids,
        )
        stack.extend(variant.variants)


@router.get("", response_class=HTMLResponse)
def list_armories(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user(optional=True)),
):
    if not current_user:
        return RedirectResponse(url="/auth/login", status_code=303)

    query = (
        select(models.Armory)
        .options(
            selectinload(models.Armory.parent),
            selectinload(models.Armory.owner),
        )
        .order_by(models.Armory.name)
    )
    if not current_user.is_admin:
        query = query.where(
            or_(
                models.Armory.owner_id == current_user.id,
                models.Armory.owner_id.is_(None),
            )
        )
    armories = db.execute(query).scalars().all()
    mine, global_items, others = utils.split_owned(armories, current_user)
    return templates.TemplateResponse(
        "armory_list.html",
        {
            "request": request,
            "user": current_user,
            "mine": mine,
            "global_items": global_items,
            "others": others,
        },
    )


@router.post("/{armory_id}/takeover")
def takeover_armory(
    armory_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    armory = _get_armory(db, armory_id)
    if not current_user.is_admin:
        raise HTTPException(
            status_code=403,
            detail="Brak uprawnień do przejęcia zbrojowni",
        )
    armory.owner_id = None
    db.commit()
    return RedirectResponse(url="/armories", status_code=303)


@router.get("/new", response_class=HTMLResponse)
def new_armory_form(
    request: Request,
    current_user: models.User = Depends(get_current_user()),
):
    return templates.TemplateResponse(
        "armory_new.html",
        {"request": request, "user": current_user, "error": None},
    )


@router.post("/new")
def create_armory(
    request: Request,
    name: str = Form(...),
    is_global: str | None = Form(None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    cleaned_name = name.strip()
    if not cleaned_name:
        return templates.TemplateResponse(
            "armory_new.html",
            {
                "request": request,
                "user": current_user,
                "error": "Nazwa zbrojowni jest wymagana.",
            },
        )

    owner_id = current_user.id
    if _parse_bool(is_global):
        if not current_user.is_admin:
            raise HTTPException(status_code=403, detail="Tylko administrator może tworzyć globalne zbrojownie")
        owner_id = None

    armory = models.Armory(name=cleaned_name, owner_id=owner_id)
    db.add(armory)
    db.commit()
    return RedirectResponse(url=f"/armories/{armory.id}", status_code=303)


@router.get("/{armory_id}", response_class=HTMLResponse)
def view_armory(
    armory_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user(optional=True)),
):
    if not current_user:
        return RedirectResponse(url="/auth/login", status_code=303)

    armory = _get_armory(db, armory_id)
    _ensure_armory_view_access(armory, current_user)

    if armory.parent_id is not None:
        utils.ensure_armory_variant_sync(db, armory)

    selected_weapon_id: int | None = None
    selected_weapon_param = request.query_params.get("selected_weapon")
    if selected_weapon_param:
        try:
            selected_weapon_id = int(selected_weapon_param)
        except (TypeError, ValueError):
            selected_weapon_id = None

    return _render_armory_detail(
        request=request,
        db=db,
        armory=armory,
        current_user=current_user,
        error=None,
        selected_weapon_id=selected_weapon_id,
    )


@router.post("/{armory_id}/rename")
def rename_armory(
    armory_id: int,
    request: Request,
    name: str = Form(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    armory = _get_armory(db, armory_id)
    _ensure_armory_edit_access(armory, current_user)

    cleaned_name = name.strip()
    if not cleaned_name:
        weapon_collection = _armory_weapons(db, armory)
        weapons = list(weapon_collection.items)
        weapon_tree = weapon_collection.payload
        weapon_rows = [
            {
                "instance": weapon,
                "overrides": {
                    field: getattr(weapon, field) is not None
                    for field in OVERRIDABLE_FIELDS
                },
                "cost": costs.weapon_cost(weapon),
                "abilities": _weapon_tags_payload(weapon.effective_tags),
            }
            for weapon in weapons
        ]
        weapon_tree = _weapon_tree_payload(weapon_rows)
        return templates.TemplateResponse(
            "armory_detail.html",
            {
                "request": request,
                "user": current_user,
                "armory": armory,
                "weapons": weapon_rows,
                "weapon_tree": weapon_tree,
                "can_edit": True,
                "can_delete": not armory.variants and not armory.armies,
                "parent_chain": list(reversed(_parent_chain(armory))),
                "parent_options": _eligible_new_parents(db, armory, current_user),
                "form_values": _weapon_form_values(None),
                "error": "Nazwa zbrojowni jest wymagana.",
                "warning": None,
            },
        )

    armory.name = cleaned_name
    db.commit()
    return RedirectResponse(url=f"/armories/{armory.id}", status_code=303)


@router.post("/{armory_id}/change-parent")
def change_armory_parent(
    armory_id: int,
    request: Request,
    new_parent_id: str = Form(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    armory = _get_armory(db, armory_id)
    _ensure_armory_edit_access(armory, current_user)

    cleaned = (new_parent_id or "").strip()
    new_parent: models.Armory | None = None
    if cleaned:
        try:
            new_parent_int = int(cleaned)
        except ValueError:
            raise HTTPException(status_code=400, detail="Nieprawidłowe ID rodzica.")
        if new_parent_int == armory.id:
            raise HTTPException(status_code=400, detail="Zbrojownia nie może być swoim rodzicem.")
        new_parent = db.get(models.Armory, new_parent_int)
        if new_parent is None:
            raise HTTPException(status_code=404, detail="Wybrany rodzic nie istnieje.")
        _ensure_armory_view_access(new_parent, current_user)
        if new_parent.id in _collect_armory_descendant_ids(armory):
            raise HTTPException(
                status_code=400,
                detail="Nie można ustawić potomka jako rodzica (cykl).",
            )

    new_chain_ids: set[int] = set()
    if new_parent is not None:
        new_chain_ids = {new_parent.id} | {a.id for a in _parent_chain(new_parent)}

    armory_weapons = (
        db.execute(
            select(models.Weapon).where(
                models.Weapon.armory_id == armory.id,
                models.Weapon.army_id.is_(None),
            )
        )
        .scalars()
        .all()
    )
    for weapon in armory_weapons:
        if (
            weapon.parent_id is None
            or weapon.parent is None
            or not utils.is_armory_catalog_weapon(weapon)
        ):
            continue
        parent_armory_id = weapon.parent.armory_id
        if parent_armory_id not in new_chain_ids:
            _materialize_weapon(weapon)
            _update_weapon_cost(weapon)

    armory.parent_id = new_parent.id if new_parent is not None else None
    db.flush()

    if new_parent is not None:
        utils.ensure_armory_variant_sync(db, armory)
    _sync_descendant_variants(db, armory)
    db.commit()
    return RedirectResponse(url=f"/armories/{armory.id}", status_code=303)


@router.post("/{armory_id}/delete")
def delete_armory(
    armory_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    armory = _get_armory(db, armory_id)
    _ensure_armory_edit_access(armory, current_user)

    has_variants = db.execute(
        select(models.Armory.id).where(models.Armory.parent_id == armory.id)
    ).first()
    if has_variants:
        raise HTTPException(status_code=400, detail="Najpierw usuń powiązane warianty")
    has_armies = db.execute(
        select(models.Army.id).where(models.Army.armory_id == armory.id)
    ).first()
    if has_armies:
        raise HTTPException(status_code=400, detail="Zbrojownia jest używana przez armię")

    db.delete(armory)
    db.commit()
    return RedirectResponse(url="/armories", status_code=303)


@router.post("/{armory_id}/copy")
def copy_armory(
    armory_id: int,
    request: Request,
    name: str = Form(...),
    is_global: str | None = Form(None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    source = _get_armory(db, armory_id)
    _ensure_armory_view_access(source, current_user)

    cleaned_name = name.strip()
    if not cleaned_name:
        raise HTTPException(status_code=400, detail="Nazwa kopii jest wymagana")

    owner_id = current_user.id
    if _parse_bool(is_global):
        if not current_user.is_admin:
            raise HTTPException(status_code=403, detail="Tylko administrator może tworzyć globalne zbrojownie")
        owner_id = None

    new_armory = models.Armory(
        name=cleaned_name,
        owner_id=owner_id,
        parent=source.parent if source.parent_id is not None else None,
    )
    db.add(new_armory)
    db.flush()

    if source.parent_id is not None:
        utils.ensure_armory_variant_sync(db, new_armory)
        db.flush()

        source_weapons = (
            db.execute(
                select(models.Weapon)
                .where(models.Weapon.armory_id == source.id, models.Weapon.army_id.is_(None))
                .options(selectinload(models.Weapon.parent))
            )
            .scalars()
            .all()
        )
        new_variant_weapons = (
            db.execute(
                select(models.Weapon).where(models.Weapon.armory_id == new_armory.id)
            )
            .scalars()
            .all()
        )
        new_weapons_by_parent = {
            weapon.parent_id: weapon
            for weapon in new_variant_weapons
            if weapon.parent_id is not None
        }

        for weapon in source_weapons:
            if not utils.is_armory_catalog_weapon(weapon):
                continue
            if weapon.parent_id is not None:
                clone = new_weapons_by_parent.get(weapon.parent_id)
                if not clone:
                    continue
                for field in OVERRIDABLE_FIELDS:
                    setattr(clone, field, getattr(weapon, field))
                clone.cached_cost = weapon.cached_cost
                continue

            clone = models.Weapon(
                armory=new_armory,
                owner_id=new_armory.owner_id,
                name=weapon.name,
                range=weapon.range,
                attacks=weapon.attacks,
                ap=weapon.ap,
                tags=weapon.tags,
                notes=weapon.notes,
            )
            cached_cost = weapon.cached_cost
            if cached_cost is None:
                cached_cost = costs.weapon_cost(clone)
            clone.cached_cost = cached_cost
            db.add(clone)

        utils.ensure_armory_variant_sync(db, new_armory)
        db.flush()
    else:
        weapon_collection = _armory_weapons(db, source)
        for weapon in weapon_collection.items:
            clone = models.Weapon(
                armory=new_armory,
                owner_id=new_armory.owner_id,
                name=weapon.effective_name,
                range=weapon.effective_range,
                attacks=weapon.effective_attacks,
                ap=weapon.effective_ap,
                tags=weapon.effective_tags,
                notes=weapon.effective_notes,
            )
            cached_cost = weapon.effective_cached_cost
            if cached_cost is not None:
                clone.cached_cost = cached_cost
            else:
                clone.cached_cost = costs.weapon_cost(clone)
            db.add(clone)

    db.commit()
    return RedirectResponse(url=f"/armories/{new_armory.id}", status_code=303)


@router.post("/{armory_id}/variant")
def create_variant(
    armory_id: int,
    request: Request,
    name: str = Form(...),
    is_global: str | None = Form(None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    base_armory = _get_armory(db, armory_id)
    _ensure_armory_view_access(base_armory, current_user)

    cleaned_name = name.strip()
    if not cleaned_name:
        raise HTTPException(status_code=400, detail="Nazwa wariantu jest wymagana")

    owner_id = current_user.id
    if _parse_bool(is_global):
        if not current_user.is_admin:
            raise HTTPException(status_code=403, detail="Tylko administrator może tworzyć globalne zbrojownie")
        owner_id = None

    variant = models.Armory(name=cleaned_name, owner_id=owner_id, parent=base_armory)
    db.add(variant)
    db.flush()
    utils.ensure_armory_variant_sync(db, variant)
    db.commit()
    return RedirectResponse(url=f"/armories/{variant.id}", status_code=303)


@router.get("/{armory_id}/weapons/new", response_class=HTMLResponse)
def new_weapon_form(
    armory_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    armory = _get_armory(db, armory_id)
    _ensure_armory_edit_access(armory, current_user)

    return templates.TemplateResponse(
        "armory_weapon_form.html",
        {
            "request": request,
            "user": current_user,
            "armory": armory,
            "weapon": None,
            "form_values": _weapon_form_values(None),
            "range_options": RANGE_OPTIONS,
            "parent_defaults": None,
            "weapon_abilities": WEAPON_DEFINITION_PAYLOAD,
            "inheritance_options": _build_inheritance_options(db, armory, None),
            "current_inheritance": None,

            "error": None,
        },
    )


@router.post("/{armory_id}/weapons/new")
def create_weapon(
    armory_id: int,
    request: Request,
    name: str = Form(...),
    range: str = Form(""),
    attacks: str = Form(""),
    ap: str = Form(""),

    abilities: str | None = Form(None),

    notes: str | None = Form(None),
    inherit_parent_weapon_id: str = Form(""),
    inherit_armory_id: str = Form(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    armory = _get_armory(db, armory_id)
    _ensure_armory_edit_access(armory, current_user)

    cleaned_name = name.strip()

    ability_items = _parse_ability_payload(abilities)

    if not cleaned_name:
        return templates.TemplateResponse(
            "armory_weapon_form.html",
            {
                "request": request,
                "user": current_user,
                "armory": armory,
                "weapon": None,
                "form_values": {
                    "name": name,
                    "range": range,
                    "attacks": attacks,
                    "ap": ap,

                    "tags": _serialize_weapon_tags(ability_items),
                    "notes": notes or "",
                    "abilities": ability_items,
                },
                "range_options": RANGE_OPTIONS,
                "parent_defaults": None,
                "weapon_abilities": WEAPON_DEFINITION_PAYLOAD,
                "inheritance_options": _build_inheritance_options(db, armory, None),
                "current_inheritance": None,
                "error": "Nazwa broni jest wymagana.",
            },
        )

    try:
        attacks_value = _parse_optional_float(attacks)
        ap_value = _parse_optional_int(ap)
    except ValueError as exc:
        return templates.TemplateResponse(
            "armory_weapon_form.html",
            {
                "request": request,
                "user": current_user,
                "armory": armory,
                "weapon": None,
                "form_values": {
                    "name": name,
                    "range": range,
                    "attacks": attacks,
                    "ap": ap,
                    "tags": _serialize_weapon_tags(ability_items),
                    "notes": notes or "",
                    "abilities": ability_items,
                },
                "weapon_abilities": WEAPON_DEFINITION_PAYLOAD,
                "inheritance_options": _build_inheritance_options(db, armory, None),
                "current_inheritance": None,
                "error": str(exc),
            },
        )

    if attacks_value is None:
        attacks_value = 1.0
    if ap_value is None:
        ap_value = 0


    tags_text = _serialize_weapon_tags(ability_items)

    weapon = models.Weapon(
        armory=armory,
        owner_id=armory.owner_id,
        name=cleaned_name,
        range=range.strip(),
        attacks=attacks_value,
        ap=ap_value,

        tags=tags_text or None,

        notes=(notes or "").strip() or None,
    )
    db.add(weapon)
    db.flush()

    _apply_inheritance_selection(db, armory, weapon, inherit_parent_weapon_id)
    if weapon.parent is not None:
        parent = weapon.parent
        if weapon.name == parent.effective_name:
            weapon.name = None
        if weapon.range == parent.effective_range:
            weapon.range = None
        if weapon.attacks is not None and math.isclose(
            weapon.attacks, parent.effective_attacks, rel_tol=1e-9, abs_tol=1e-9
        ):
            weapon.attacks = None
        if weapon.ap is not None and weapon.ap == parent.effective_ap:
            weapon.ap = None
        inherited_tags = parent.effective_tags or ""
        if (weapon.tags or "") == inherited_tags:
            weapon.tags = None
        if weapon.notes == parent.effective_notes:
            weapon.notes = None

    _update_weapon_cost(weapon)
    db.flush()
    _sync_descendant_variants(db, armory, protected_weapon_ids={weapon.id})
    db.commit()
    return RedirectResponse(url=f"/armories/{armory.id}", status_code=303)


@router.get("/{armory_id}/weapons/import", response_class=HTMLResponse)
def import_weapon_form(
    armory_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    armory = _get_armory(db, armory_id)
    _ensure_armory_edit_access(armory, current_user)

    return templates.TemplateResponse(
        "armory_weapon_import.html",
        {
            "request": request,
            "user": current_user,
            "armory": armory,
            "import_options": _build_import_options(db, armory, current_user),
            "error": None,
        },
    )


@router.post("/{armory_id}/weapons/import")
def import_weapon(
    armory_id: int,
    request: Request,
    source_weapon_id: str = Form(""),
    source_armory_id: str = Form(""),
    set_as_parent: str | None = Form(None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    armory = _get_armory(db, armory_id)
    _ensure_armory_edit_access(armory, current_user)

    def _render_error(message: str) -> HTMLResponse:
        return templates.TemplateResponse(
            "armory_weapon_import.html",
            {
                "request": request,
                "user": current_user,
                "armory": armory,
                "import_options": _build_import_options(db, armory, current_user),
                "error": message,
            },
            status_code=400,
        )

    try:
        src_id = int((source_weapon_id or "").strip())
    except ValueError:
        return _render_error("Wybierz broń do zaimportowania.")

    source = db.get(models.Weapon, src_id)
    if source is None or not utils.is_armory_catalog_weapon(source):
        return _render_error("Wybrana broń nie istnieje.")

    descendant_ids = {arm.id for arm in _armory_descendant_chain(armory)}
    if source.armory_id not in descendant_ids:
        return _render_error("Broń musi pochodzić z podrzędnej zbrojowni.")

    promote = _parse_bool(set_as_parent)
    _ensure_armory_view_access(source.armory, current_user)
    if promote:
        _ensure_armory_edit_access(source.armory, current_user)

    new_weapon = models.Weapon(
        armory=armory,
        owner_id=armory.owner_id,
        name=source.effective_name,
        range=source.effective_range,
        attacks=float(source.effective_attacks),
        ap=int(source.effective_ap),
        tags=source.effective_tags,
        notes=source.effective_notes,
    )
    db.add(new_weapon)
    db.flush()

    if promote:
        source.parent_id = new_weapon.id
        for field in OVERRIDABLE_FIELDS:
            src_value = getattr(source, field)
            parent_value = getattr(new_weapon, field)
            if field == "attacks":
                if src_value is not None and math.isclose(
                    float(src_value), float(parent_value), rel_tol=1e-9, abs_tol=1e-9
                ):
                    source.attacks = None
                continue
            if src_value == parent_value:
                setattr(source, field, None)
        _update_weapon_cost(source)

    _update_weapon_cost(new_weapon)
    db.flush()
    _sync_descendant_variants(
        db,
        armory,
        protected_weapon_ids={new_weapon.id, source.id} if promote else {new_weapon.id},
        skip_armory_ids={source.armory_id} if promote else None,
    )
    if promote:
        db.flush()
        source_armory = db.get(models.Armory, source.armory_id)
        if source_armory and source_armory.parent_id is not None:
            local_parent = _resolve_local_parent_for_variant(
                db, db.get(models.Armory, source_armory.parent_id), new_weapon
            )
            if local_parent is not None:
                source.parent_id = local_parent.id
                _clear_disabled_parent_entry(db, source.armory_id, local_parent.id)
        db.flush()
    db.commit()
    return RedirectResponse(
        url=f"/armories/{armory.id}/weapons/{new_weapon.id}/edit", status_code=303
    )


def _get_weapon(db: Session, armory: models.Armory, weapon_id: int) -> models.Weapon:
    weapon = db.get(models.Weapon, weapon_id)
    if not weapon or weapon.armory_id != armory.id or not utils.is_armory_catalog_weapon(weapon):
        raise HTTPException(status_code=404)
    return weapon


@router.get("/{armory_id}/weapons/{weapon_id}/edit", response_class=HTMLResponse)
def edit_weapon_form(
    armory_id: int,
    weapon_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    armory = _get_armory(db, armory_id)
    _ensure_armory_edit_access(armory, current_user)
    weapon = _get_weapon(db, armory, weapon_id)

    return templates.TemplateResponse(
        "armory_weapon_form.html",
        {
            "request": request,
            "user": current_user,
            "armory": armory,
            "weapon": weapon,
            "form_values": _weapon_form_values(weapon),
            "range_options": RANGE_OPTIONS,
            "parent_defaults": _weapon_form_values(weapon.parent) if weapon and weapon.parent else None,

            "weapon_abilities": WEAPON_DEFINITION_PAYLOAD,
            "inheritance_options": _build_inheritance_options(db, armory, weapon),
            "current_inheritance": _current_inheritance(weapon),

            "error": None,
            "cancel_url": f"/armories/{armory.id}?selected_weapon={weapon.id}",
        },
    )


@router.post("/{armory_id}/weapons/{weapon_id}/edit")
def update_weapon(
    armory_id: int,
    weapon_id: int,
    request: Request,
    name: str = Form(...),
    range: str = Form(""),
    attacks: str = Form(""),
    ap: str = Form(""),

    abilities: str | None = Form(None),

    notes: str | None = Form(None),
    action: str = Form("save"),
    inherit_parent_weapon_id: str = Form(""),
    inherit_armory_id: str = Form(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    armory = _get_armory(db, armory_id)
    _ensure_armory_edit_access(armory, current_user)
    weapon = _get_weapon(db, armory, weapon_id)

    cleaned_name = name.strip()

    ability_items = _parse_ability_payload(abilities)

    if not cleaned_name:
        return templates.TemplateResponse(
            "armory_weapon_form.html",
            {
                "request": request,
                "user": current_user,
                "armory": armory,
                "weapon": weapon,
                "form_values": {
                    "name": name,
                    "range": range,
                    "attacks": attacks,
                    "ap": ap,

                    "tags": _serialize_weapon_tags(ability_items),
                    "notes": notes or "",
                    "abilities": ability_items,
                },
                "range_options": RANGE_OPTIONS,
                "parent_defaults": _weapon_form_values(weapon.parent) if weapon and weapon.parent else None,
                "weapon_abilities": WEAPON_DEFINITION_PAYLOAD,
                "inheritance_options": _build_inheritance_options(db, armory, weapon),
                "current_inheritance": _current_inheritance(weapon),

                "error": "Nazwa broni jest wymagana.",
                "cancel_url": f"/armories/{armory.id}?selected_weapon={weapon.id}",
            },
        )

    try:
        attacks_value = _parse_optional_float(attacks)
        ap_value = _parse_optional_int(ap)
    except ValueError as exc:
        return templates.TemplateResponse(
            "armory_weapon_form.html",
            {
                "request": request,
                "user": current_user,
                "armory": armory,
                "weapon": weapon,
                "form_values": {
                    "name": name,
                    "range": range,
                    "attacks": attacks,
                    "ap": ap,
                    "tags": _serialize_weapon_tags(ability_items),
                    "notes": notes or "",
                    "abilities": ability_items,
                },
                "range_options": RANGE_OPTIONS,
                "parent_defaults": _weapon_form_values(weapon.parent) if weapon and weapon.parent else None,
                "weapon_abilities": WEAPON_DEFINITION_PAYLOAD,
                "inheritance_options": _build_inheritance_options(db, armory, weapon),
                "current_inheritance": _current_inheritance(weapon),

                "error": str(exc),
                "cancel_url": f"/armories/{armory.id}?selected_weapon={weapon.id}",
            },
        )

    cleaned_range = range.strip()
    tags_text = _serialize_weapon_tags(ability_items)
    cleaned_notes_text = (notes or "").strip()

    if action == "create_weapon":
        new_weapon = models.Weapon(
            armory=armory,
            owner_id=armory.owner_id,
            name=cleaned_name,
            range=cleaned_range,
            attacks=attacks_value if attacks_value is not None else 1.0,
            ap=ap_value if ap_value is not None else 0,
            tags=tags_text or None,
            notes=cleaned_notes_text or None,
        )
        _update_weapon_cost(new_weapon)
        db.add(new_weapon)
        db.flush()
        _sync_descendant_variants(db, armory)
        db.commit()
        return RedirectResponse(
            url=f"/armories/{armory.id}/weapons/{new_weapon.id}/edit", status_code=303
        )

    if action == "create_variant":
        parent = _resolve_local_parent_for_variant(db, armory, weapon)
        protected_parent_id = parent.id
        _clear_disabled_parent_entry(db, armory.id, protected_parent_id)
        variant_name = None if cleaned_name == parent.effective_name else cleaned_name
        variant_range = None if cleaned_range == parent.effective_range else cleaned_range
        variant_attacks_input = (
            attacks_value if attacks_value is not None else parent.effective_attacks
        )
        if math.isclose(
            variant_attacks_input,
            parent.effective_attacks,
            rel_tol=1e-9,
            abs_tol=1e-9,
        ):
            variant_attacks = None
        else:
            variant_attacks = variant_attacks_input

        variant_ap_input = ap_value if ap_value is not None else parent.effective_ap
        variant_ap = None if variant_ap_input == parent.effective_ap else variant_ap_input

        cleaned_tags = tags_text or ""
        inherited_tags = parent.effective_tags or ""
        variant_tags = None if cleaned_tags == inherited_tags else cleaned_tags

        cleaned_notes = cleaned_notes_text or None
        variant_notes = None if cleaned_notes == parent.effective_notes else cleaned_notes

        if (
            variant_name is None
            and variant_range is None
            and variant_attacks is None
            and variant_ap is None
            and variant_tags is None
            and variant_notes is None
        ):
            existing_weapon = (
                db.execute(
                    select(models.Weapon).where(
                        models.Weapon.armory_id == armory.id,
                        models.Weapon.parent_id == parent.id,
                        models.Weapon.name.is_(None),
                        models.Weapon.range.is_(None),
                        models.Weapon.attacks.is_(None),
                        models.Weapon.ap.is_(None),
                        models.Weapon.tags.is_(None),
                        models.Weapon.notes.is_(None),
                    )
                )
                .scalars()
                .first()
            )
            if existing_weapon:
                target_armory_id = (
                    existing_weapon.armory_id
                    if existing_weapon.armory_id is not None
                    else armory.id
                )
                return RedirectResponse(
                    url=f"/armories/{target_armory_id}/weapons/{existing_weapon.id}/edit",
                    status_code=303,
                )

        new_weapon = models.Weapon(
            armory_id=armory.id,
            owner_id=armory.owner_id,
            parent_id=parent.id,
            army_id=None,
            name=variant_name,
            range=variant_range,
            attacks=variant_attacks,
            ap=variant_ap,
            tags=variant_tags,
            notes=variant_notes,
        )

        _update_weapon_cost(new_weapon)
        db.add(new_weapon)
        db.flush()
        parent_armory_id = new_weapon.parent.armory_id if new_weapon.parent else None
        if parent_armory_id != armory.id:
            logger.warning(
                "Rejecting cross-armory weapon variant: armory_id=%s weapon_id=%s parent_id=%s parent_armory_id=%s",
                armory.id,
                new_weapon.id,
                new_weapon.parent_id,
                parent_armory_id,
            )
            db.rollback()
            raise HTTPException(
                status_code=400,
                detail="Nie można utworzyć wariantu z rodzicem spoza bieżącej zbrojowni.",
            )
        _sync_descendant_variants(
            db,
            armory,
            protected_weapon_ids={protected_parent_id, new_weapon.id},
        )
        parent_after_sync = db.get(models.Weapon, protected_parent_id)
        new_weapon_after_sync = db.get(models.Weapon, new_weapon.id)
        if (
            parent_after_sync is None
            or new_weapon_after_sync is None
            or new_weapon_after_sync.parent_id != protected_parent_id
        ):
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail=(
                    "Naruszenie integralności wariantu: rodzic wariantu został usunięty "
                    "lub relacja parent-child jest niepoprawna."
                ),
            )
        db.commit()
        return RedirectResponse(
            url=f"/armories/{armory.id}/weapons/{new_weapon.id}/edit", status_code=303
        )

    inheritance_changed = _apply_inheritance_selection(
        db, armory, weapon, inherit_parent_weapon_id
    )

    if weapon.parent:
        parent = weapon.parent
        weapon.name = None if cleaned_name == parent.effective_name else cleaned_name
    else:
        weapon.name = cleaned_name

    if weapon.parent:
        weapon.range = None if cleaned_range == weapon.parent.effective_range else cleaned_range
    else:
        weapon.range = cleaned_range

    if attacks_value is None:
        if weapon.parent:
            weapon.attacks = None
        else:
            attacks_value = weapon.attacks if weapon.attacks is not None else 1.0
            weapon.attacks = attacks_value
    else:
        if weapon.parent and math.isclose(attacks_value, weapon.parent.effective_attacks, rel_tol=1e-9, abs_tol=1e-9):
            weapon.attacks = None
        else:
            weapon.attacks = attacks_value

    if ap_value is None:
        if weapon.parent:
            weapon.ap = None
        else:
            weapon.ap = weapon.ap if weapon.ap is not None else 0
    else:
        if weapon.parent and ap_value == weapon.parent.effective_ap:
            weapon.ap = None
        else:
            weapon.ap = ap_value

    cleaned_tags = tags_text or ""
    if weapon.parent:
        inherited_tags = weapon.parent.effective_tags or ""
        weapon.tags = None if cleaned_tags == inherited_tags else cleaned_tags
    else:
        weapon.tags = cleaned_tags or None

    cleaned_notes = cleaned_notes_text or None
    if weapon.parent:
        weapon.notes = None if cleaned_notes == weapon.parent.effective_notes else cleaned_notes
    else:
        weapon.notes = cleaned_notes

    _update_weapon_cost(weapon)

    if weapon.id is not None:
        from .armies import _weapon_spell_details

        base_label, description, cost = _weapon_spell_details(weapon)
        linked_spells = (
            db.execute(
                select(models.ArmySpell).where(models.ArmySpell.weapon_id == weapon.id)
            )
            .scalars()
            .all()
        )
        for spell in linked_spells:
            spell.base_label = base_label
            spell.description = description
            spell.cost = cost

    if inheritance_changed:
        db.flush()
        _sync_descendant_variants(
            db, armory, protected_weapon_ids={weapon.id}
        )

    db.commit()
    selected_param = f"?selected_weapon={weapon.id}" if weapon.id is not None else ""
    return RedirectResponse(
        url=f"/armories/{armory.id}{selected_param}", status_code=303
    )


@router.post("/{armory_id}/weapons/{weapon_id}/delete")
def delete_weapon(
    armory_id: int,
    weapon_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user()),
):
    armory = _get_armory(db, armory_id)
    _ensure_armory_edit_access(armory, current_user)
    weapon = _get_weapon(db, armory, weapon_id)

    weapon_ids = set(_weapon_chain_ids(db, weapon))

    default_units = (
        db.execute(
            select(models.Unit)
            .join(models.Army)
            .where(
                models.Unit.default_weapon_id.in_(weapon_ids),
                models.Army.armory_id == armory.id,
            )
        )
        .scalars()
        .all()
    )
    if default_units:
        unit_names = sorted({unit.name for unit in default_units})
        error = (
            "Nie można usunąć broni, jest ustawiona jako domyślna dla jednostek: "
            + ", ".join(unit_names)
        )
        return _render_armory_detail(
            request=request,
            db=db,
            armory=armory,
            current_user=current_user,
            error=error,
            selected_weapon_id=weapon.id,
        )

    _disable_inherited_weapon(db, armory, weapon)
    _cleanup_weapon_references(db, armory, weapon_ids)
    _delete_weapon_chain(db, weapon)
    db.commit()
    return RedirectResponse(url=f"/armories/{armory.id}", status_code=303)
