"""Dopasowanie kolekcji do rozpiski, zapis profili i pamięć ręcznych wyborów."""

from __future__ import annotations

import json
from collections import Counter
from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from .. import models
from ..data import abilities as ability_catalog
from .costs import ability_link_loadout_key, calculate_roster_unit_quote
from .costs.passive_state import compute_passive_state
from .costs.role_totals import default_equipment, equipment_context, equipment_prices
from .costs.allocation import allocate, profile_proxy, selection_key, target_equipment
from .costs.budget import loadout_instance_count, require_equipment_count, require_model_count


def _coerce_int(value: Any) -> int | None:
    # Klucze/liczniki loadoutu to zawsze int lub int-stringi ("5") — float-fallback
    # zbędny.
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _weapon_multiset(weapons: Any) -> dict[int, int]:
    """Sprowadza mapę {weapon_id: count} do {int_id: dodatni int count}."""
    result: dict[int, int] = {}
    if not isinstance(weapons, dict):
        return result
    for raw_id, raw_count in weapons.items():
        wid = _coerce_int(raw_id)
        cnt = _coerce_int(raw_count)
        if wid is None or cnt is None or cnt <= 0:
            continue
        result[wid] = result.get(wid, 0) + cnt
    return result


def model_variant_signature(weapons: Any) -> str:
    """Kanoniczny, niezależny od kolejności klucz wariantu per-modelowego loadoutu.

    Uzbrojenie (broń) jest fizycznym wyróżnikiem dwóch poza tym identycznych
    modeli. Zdolności są na razie celowo pominięte: rozpiska i kolekcja trzymają
    klucze zdolności w różnych przestrzeniach (gołe ability_id vs
    ``ability_link_loadout_key``), a sama broń oddaje „wariant wyposażenia", o
    który prosił użytkownik. Rozszerzenie podpisu później jest bezpieczne — nic
    go nie utrwala (pokrycie liczone na każde załadowanie strony).
    """
    multiset = _weapon_multiset(weapons)
    if not multiset:
        return "∅"  # modele „gołe" (brak broni)
    return "|".join(f"{wid}:{multiset[wid]}" for wid in sorted(multiset))


def _model_base_weapons(cm: models.CollectionModel) -> dict[int, int]:
    """Broń bazowa modelu (z `loadout_json.weapons`, bez slotów magnetyzacji)."""
    try:
        loadout = json.loads(cm.loadout_json) if cm.loadout_json else {}
    except (json.JSONDecodeError, TypeError):
        loadout = {}
    return _weapon_multiset(loadout.get("weapons") if isinstance(loadout, dict) else None)


def _slot_option_ids(slot: models.CollectionModelSlot) -> set[int]:
    """Dozwolone bronie slotu magnetyzacji (z `option_weapon_ids_json`)."""
    try:
        ids = json.loads(slot.option_weapon_ids_json) if slot.option_weapon_ids_json else []
    except (json.JSONDecodeError, TypeError):
        ids = []
    if not isinstance(ids, list):
        return set()
    return {w for w in (_coerce_int(x) for x in ids) if w is not None}


def _slot_option_ability_keys(slot: models.CollectionModelSlot) -> list[str]:
    """Dozwolone zdolności slotu magnetyzacji (pełne klucze, `option_ability_keys_json`)."""
    raw = getattr(slot, "option_ability_keys_json", None)
    try:
        keys = json.loads(raw) if raw else []
    except (json.JSONDecodeError, TypeError):
        keys = []
    if not isinstance(keys, list):
        return []
    return [str(k) for k in keys if k]


def _mounted_item(slot, mounted=None):
    """One validated choice per slot. Numbers are weapons, a: strings are abilities."""
    sid = str(getattr(slot, "id", None))
    if isinstance(mounted, dict) and sid in mounted:
        value = mounted[sid]
        if value is None:
            return None
        if isinstance(value, str) and value.startswith("a:"):
            if value[2:] in _slot_option_ability_keys(slot):
                return value
        else:
            wid = _coerce_int(value)
            if wid in _slot_option_ids(slot):
                return wid
    wid = getattr(slot, "selected_weapon_id", None)
    if wid is not None:
        return int(wid)
    key = getattr(slot, "selected_ability_key", None)
    return f"a:{key}" if key else None


def collection_model_effective_weapons(
    cm: models.CollectionModel, mounted: dict[str, Any] | None = None
) -> dict[int, int]:
    weapons = _model_base_weapons(cm)
    for slot in cm.slots:
        wid = _mounted_item(slot, mounted)
        if isinstance(wid, int):
            weapons[wid] = weapons.get(wid, 0) + 1
    return weapons


def build_collection_index(
    db: Session, owner_id: int, unit_ids: Iterable[int]
) -> dict[int, dict[str, int]]:
    """``owned[unit_id][signature]`` = liczba posiadanych modeli danego wariantu.

    Tylko `CollectionModel` należące do `owner_id` (izolacja właściciela).
    """
    ids = [int(u) for u in {u for u in unit_ids if u is not None}]
    owned: dict[int, dict[str, int]] = {}
    if not ids:
        return owned
    rows = (
        db.execute(
            select(models.CollectionModel)
            .where(
                models.CollectionModel.owner_id == owner_id,
                models.CollectionModel.unit_id.in_(ids),
            )
            .options(selectinload(models.CollectionModel.slots))
        )
        .scalars()
        .unique()
        .all()
    )
    for cm in rows:
        cnt = int(cm.count or 0)
        if cnt <= 0:
            continue
        sig = model_variant_signature(collection_model_effective_weapons(cm))
        unit_map = owned.setdefault(cm.unit_id, {})
        unit_map[sig] = unit_map.get(sig, 0) + cnt
    return owned


def roster_needs(
    roster_items: Iterable[dict[str, Any]],
) -> tuple[dict[int, dict[str, int]], dict[int, int]]:
    """Zapotrzebowanie rozpiski na fizyczne modele.

    Zwraca ``(needed_by_variant, needed_total)``:
    - ``needed_by_variant[unit_id][signature]`` — suma `count` oddziałów w trybie
      ``per_model`` o danym wariancie (agregacja po duplikatach oddziału).
    - ``needed_total[unit_id]`` — suma `count` WSZYSTKICH oddziałów (oba tryby);
      dla oddziałów ``total`` (broń zbiorcza) brak rozbicia na warianty, więc
      liczą się tylko do sumy.
    """
    by_variant: dict[int, dict[str, int]] = {}
    total: dict[int, int] = {}
    for item in roster_items:
        ru = item.get("instance")
        if ru is None:
            continue
        unit_id = getattr(ru, "unit_id", None)
        if unit_id is None:
            continue
        count = int(getattr(ru, "count", 0) or 0)
        if count <= 0:
            continue
        total[unit_id] = total.get(unit_id, 0) + count
        loadout = item.get("loadout") or {}
        mode = str(loadout.get("mode") or "per_model").strip().lower()
        if mode == "total":
            continue
        sig = model_variant_signature(loadout.get("weapons"))
        variant_map = by_variant.setdefault(unit_id, {})
        variant_map[sig] = variant_map.get(sig, 0) + count
    return by_variant, total


def _coverage_payload(have: int, need: int, *, variant: bool, summary: str | None) -> dict[str, Any]:
    if have <= 0:
        status = "missing"
    elif have >= need:
        status = "covered"
    else:
        status = "partial"
    return {
        "status": status,
        "owned": have,
        "needed": need,
        "variant": variant,  # False => tryb total, pokrycie tylko liczbowe
        "summary": (summary or "").strip(),
    }


def coverage_for_item(
    item: dict[str, Any],
    owned: dict[int, dict[str, int]],
    needed_by_variant: dict[int, dict[str, int]],
    needed_total: dict[int, int],
) -> dict[str, Any] | None:
    """Pokrycie kolekcji dla pojedynczej karty oddziału w edytorze.

    Tryb ``per_model``: porównanie posiadanych vs potrzebnych modeli danego
    wariantu (zagregowane po całej rozpisce). Tryb ``total``: porównanie liczbowe
    sum dla całego typu oddziału (bez rozbicia na warianty).
    """
    ru = item.get("instance")
    if ru is None:
        return None
    unit_id = getattr(ru, "unit_id", None)
    if unit_id is None:
        return None
    count = int(getattr(ru, "count", 0) or 0)
    if count <= 0:
        return None

    owned_unit = owned.get(unit_id, {})
    loadout = item.get("loadout") or {}
    mode = str(loadout.get("mode") or "per_model").strip().lower()
    summary = item.get("loadout_summary")

    if mode == "total":
        have = sum(owned_unit.values())
        need = needed_total.get(unit_id, count)
        return _coverage_payload(have, need, variant=False, summary=summary)

    sig = model_variant_signature(loadout.get("weapons"))
    have = owned_unit.get(sig, 0)
    need = needed_by_variant.get(unit_id, {}).get(sig, count)
    return _coverage_payload(have, need, variant=True, summary=summary)


# ── Faza 2b: komponowanie oddziału z modeli (modele → suma) ─────────────────

def fetch_owned_models(
    db: Session, owner_id: int, unit_id: int
) -> list[models.CollectionModel]:
    """Modele kolekcji danego użytkownika dla danego typu oddziału (ze slotami)."""
    return (
        db.execute(
            select(models.CollectionModel)
            .where(
                models.CollectionModel.owner_id == owner_id,
                models.CollectionModel.unit_id == unit_id,
            )
            .options(selectinload(models.CollectionModel.slots))
            .order_by(models.CollectionModel.position, models.CollectionModel.id)
        )
        .scalars()
        .unique()
        .all()
    )


def describe_owned_models(
    collection_models: Iterable[models.CollectionModel],
    weapon_names: dict[int, str],
    ability_names: dict[str, str] | None = None,
    ability_cost_map: dict[str | int, float] | None = None,
) -> list[dict[str, Any]]:
    """Formatuje modele do wyboru w „Trybie modeli": efektywna broń + zdolności.

    ``weapons`` to efektywne uzbrojenie (bazowe + zamontowane sloty) jako
    ``{str(weapon_id): count}`` — podgląd dla modeli bez slotów; dla modeli ze
    slotami frontend przelicza z ``base_weapons`` + wyborów ``slots``. ``summary``
    zawiera broń oraz (po „•") nazwy zdolności. ``ability_names`` mapuje **pełny
    klucz zdolności** → nazwa display (z wartością, np. „Aura: Kontra").

    ``ability_cost_map`` (pełny klucz zdolności → koszt) pozwala policzyć ``ability_cost``
    — koszt zdolności niesionych przez model. Front dolicza go do bazy + broni,
    dając „pełny koszt modelu" w Rozpisce (broń liczona z żywej magnetyzacji).
    """
    ability_names = ability_names or {}
    ability_cost_map = ability_cost_map or {}
    result: list[dict[str, Any]] = []
    for cm in collection_models:
        weapons = collection_model_effective_weapons(cm)
        weapon_parts = []
        for wid in sorted(weapons):
            name = weapon_names.get(wid, f"Broń #{wid}")
            cnt = weapons[wid]
            weapon_parts.append(f"{name} ×{cnt}" if cnt > 1 else name)
        # Pełne klucze zdolności modelu (baza + sloty) — raz; z nich etykiety i koszt.
        ability_keys = _model_ability_keys(cm)
        ability_labels = []
        ability_cost = 0.0
        for k in ability_keys:
            # Pełny klucz (z wartością); gdy nieznany (np. armia zmieniła wartość
            # po rejestracji modelu) — fallback do nazwy po gołym id, spójnie z
            # composition_groups (zamiast pomijać zdolność).
            name = ability_names.get(k) or ability_names.get(k.split(":", 1)[0])
            if name:
                ability_labels.append(name)
            bid = _coerce_int(k.split(":", 1)[0])
            if bid is not None:
                ability_cost += ability_cost_map.get(k, ability_cost_map.get(bid, 0.0))
        summary = ", ".join(weapon_parts) if weapon_parts else "—"
        if ability_labels:
            summary += " • " + ", ".join(ability_labels)
        slots = []
        for slot in cm.slots:
            options = [
                {"id": oid, "name": weapon_names.get(oid, f"Broń #{oid}")}
                for oid in sorted(_slot_option_ids(slot))
            ]
            options.extend(
                {"id": "a:" + key, "name": ability_names[key]}
                for key in _slot_option_ability_keys(slot) if key in ability_names
            )
            if options:
                slots.append({
                    "id": slot.id, "name": slot.name,
                    "selected": _mounted_item(slot), "options": options,
                })
        result.append({
            "id": cm.id,
            "label": (cm.label or "").strip(),
            "count": int(cm.count or 0),
            "weapons": {str(wid): cnt for wid, cnt in weapons.items()},
            "base_weapons": {str(wid): cnt for wid, cnt in _model_base_weapons(cm).items()},
            "slots": slots,
            "abilities": ability_labels,
            "ability_cost": round(ability_cost, 2),
            "summary": summary,
        })
        if any(isinstance(option["id"], str) for slot in slots for option in slot["options"]):
            result[-1]["base_abilities"] = _model_ability_keys(cm, base_only=True)
    return result


# ── Faza 2b.1: agregacja serwerowa (modele → suma), zdolności, proxy ─────────

def _unit_weapon_ids(unit: models.Unit) -> set[int]:
    """Pula dozwolonej broni oddziału (do walidacji broni proxy)."""
    ids: set[int] = set()
    for link in getattr(unit, "weapon_links", []) or []:
        if getattr(link, "weapon_id", None) is not None:
            ids.add(int(link.weapon_id))
    default_id = getattr(unit, "default_weapon_id", None)
    if default_id is not None:
        ids.add(int(default_id))
    return ids


def _model_ability_keys(cm: models.CollectionModel, mounted=None, *, base_only=False) -> list[str]:
    """Pełne klucze zdolności modelu (`ability_link_loadout_key`, np. `"50:kontra|6"`).

    Obejmuje zdolności bazowe (`loadout_json.abilities`) ORAZ zamontowane w slotach
    magnetyzacji (`slot.selected_ability_key`) — magnetyzacja może przełączać
    zdolności, nie tylko broń.
    """
    try:
        loadout = json.loads(cm.loadout_json) if cm.loadout_json else {}
    except (json.JSONDecodeError, TypeError):
        loadout = {}
    abilities = loadout.get("abilities") if isinstance(loadout, dict) else None
    keys: list[str] = []
    if isinstance(abilities, dict):
        for key, val in abilities.items():
            if val:
                keys.append(str(key))
    if not base_only:
        for slot in getattr(cm, "slots", []) or []:
            choice = _mounted_item(slot, mounted)
            if isinstance(choice, str):
                keys.append(choice[2:])
    return keys


def unit_ability_display(unit: models.Unit) -> dict[str, str]:
    """Mapa nazw zdolności oddziału do wyświetlania: ``{pełny_klucz: nazwa}``.

    Nazwa uwzględnia wartość parametru (np. „Aura: Kontra" zamiast generycznego
    „Aura: Zdolność") przez ``ability_catalog.display_with_value`` — spójnie z
    ``collections._ability_options``. Dodatkowo wpis fallback ``{str(bare_id):
    nazwa_generyczna}`` dla wyszukań po samym id (np. proxy bez wartości).
    """
    out: dict[str, str] = {}
    for link in getattr(unit, "abilities", []) or []:
        ability = getattr(link, "ability", None)
        if ability is None:
            continue
        value = None
        params = getattr(link, "params_json", None)
        if params:
            try:
                value = json.loads(params).get("value")
            except (json.JSONDecodeError, TypeError, AttributeError):
                value = None
        slug = ability_catalog.slug_for_name(ability.name)
        definition = ability_catalog.find_definition(slug) if slug else None
        if definition is not None and value is not None:
            display_name = ability_catalog.display_with_value(definition, str(value))
        else:
            display_name = ability.name
        key = ability_link_loadout_key(link)
        if key:
            out[key] = display_name
        bid = getattr(ability, "id", None)
        if bid is not None:
            out.setdefault(str(bid), ability.name)  # fallback po samym id → generyczna
    return out


def compose_loadout(
    unit: models.Unit,
    selection: Iterable[dict[str, Any]],
    base_loadout: dict[str, Any] | None,
    owned_by_id: dict[int, models.CollectionModel],
    *,
    include_model_loadouts: bool = False,
    saved_profiles=(),
    strict_proxy=False,
) -> tuple[dict[str, Any], int]:
    """Aggregate validated selected models, retaining parameterized ability keys."""
    valid_weapon_ids = _unit_weapon_ids(unit)
    valid_keys = _ability_keys(unit)
    weapons: dict[str, int] = {}
    active: dict[str, int] = {}
    aura: dict[str, int] = {}
    model_loadouts: list[dict[str, Any]] = []
    # Historical proxy equipment may no longer be selectable. Only allow the
    # exact copies already persisted for this unit, never arbitrary client IDs.
    originals = {}
    for profile in saved_profiles or ():
        originals.setdefault(selection_key(profile_proxy(profile)), []).append(profile)
    count = 0

    def _model_abilities(base_ids: Iterable[Any]) -> dict[str, dict[str, int]]:
        result: dict[str, dict[str, int]] = {"active": {}, "aura": {}}
        for raw in base_ids:
            key = _resolve_key(raw, valid_keys)
            section = valid_keys.get(key)
            if section in result:
                costs = result[section]
                costs[key] = costs.get(key, 0) + 1
        return result

    for entry in selection or []:
        if not isinstance(entry, dict):
            continue
        qty = _coerce_int(entry.get("qty")) or 0
        if qty <= 0:
            continue
        cm_id = _coerce_int(entry.get("id")) if entry.get("id") is not None else None
        cm = owned_by_id.get(cm_id) if cm_id is not None else None
        if cm_id is not None and cm is None:
            continue  # obcy/nieznany model — pomijamy (izolacja właściciela)
        require_model_count(count + qty)
        if cm is not None:
            equipment = collection_model_effective_weapons(cm, entry.get("mounted"))
            ability_ids = _model_ability_keys(cm, entry.get("mounted"))
        else:
            equipment = _weapon_multiset(entry.get("weapons"))
            ability_ids = entry.get("abilities") or []
        model = _model_abilities(ability_ids)
        model["weapons"] = {
            str(wid): c for wid, c in equipment.items() if cm is not None or wid in valid_weapon_ids
        }
        if cm is None and originals:
            copies = originals.get(selection_key(entry), [])
            if len(copies) >= qty:
                model = copies[-1]
                del copies[-qty:]
        if cm is None and strict_proxy:
            # Reject a stale edit instead of saving a different, stripped proxy.
            require_equipment_count(sum(model["weapons"].values()) * qty + len(ability_ids) * qty)
            if (model["weapons"] != {k: v for k, v in entry.get("weapons", {}).items() if v}
                    or len(ability_ids) != sum(model["active"].values()) + sum(model["aura"].values())):
                continue
        count += qty
        for section, total in (("weapons", weapons), ("active", active), ("aura", aura)):
            for key, amount in model[section].items():
                total[key] = total.get(key, 0) + qty * amount
        if include_model_loadouts:
            model_loadouts.extend([model] * qty)
    require_equipment_count(loadout_instance_count(weapons.values(), active.values(), aura.values(), multiplier=1))
    loadout = dict(base_loadout) if isinstance(base_loadout, dict) else {}
    loadout["weapons"] = weapons
    loadout["active"] = active
    loadout["aura"] = aura
    loadout["mode"] = "total"
    if include_model_loadouts:
        loadout["_model_loadouts"] = model_loadouts
    return loadout, count


def model_unit_cost(unit: models.Unit, cm: models.CollectionModel) -> float:
    """Koszt oddziału złożonego z JEDNEGO danego modelu — silnikiem (SSOT).

    Loadout budujemy jak przy komponowaniu (`compose_loadout`): efektywna broń
    (baza + magnetyzacja) + aktywne/aury niesione przez model; `count=1` →
    `selected_total` = koszt pojedynczego modelu (z rabatem roli jak w oddziale).
    Zdolności pasywne — jak przy kompozycji — są oddziałowe, więc pomijane.
    """
    loadout, _ = compose_loadout(
        unit, [{"id": cm.id, "qty": 1}], {}, {cm.id: cm}, include_model_loadouts=True,
    )
    quote = calculate_roster_unit_quote(
        unit, loadout, 1, include_item_costs=False, model_loadouts=loadout["_model_loadouts"],
    )
    return round(float(quote.get("selected_total") or 0.0), 2)


def parse_selection(raw: Any) -> list[dict[str, Any]]:
    """Parsuje ``composed_models_json`` do listy wpisów (puste przy błędzie)."""
    if isinstance(raw, list):
        return [e for e in raw if isinstance(e, dict)]
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    return [e for e in data if isinstance(e, dict)] if isinstance(data, list) else []


def update_manual_history(ru, selection, profiles, order=None):
    """Keep inactive preferences and remove newest active copies first."""
    history = parse_selection(ru.manual_models_json)
    before = Counter()
    for row in parse_selection(ru.composed_models_json):
        before[selection_key(row)] += row["qty"]
    additions = []
    offset = 0
    for i, row in enumerate(selection):
        key = selection_key(row)
        qty = row["qty"]
        extra = max(0, qty - before[key])
        before[key] = max(0, before[key] - qty)
        if extra:
            entry = {k: v for k, v in row.items() if k != "qty"}
            priority = order[i] if order and i < len(order) and type(order[i]) is int else i
            for profile in profiles[offset + qty - extra:offset + qty]:
                additions.append((priority, {"entry": entry, "profile": profile, "current": entry}))
        offset += qty
    result = [pref for _, pref in sorted(additions, key=lambda a: a[0], reverse=True)]
    for pref in history:
        if pref["current"] is not None:
            key = selection_key(pref["current"])
            if before[key] > 0:
                before[key] -= 1
                continue
        result.append(pref)
    # Bound stored history independently of the current selection.
    require_equipment_count(len(result))
    ru.manual_models_json = json.dumps(result, ensure_ascii=False)


def used_in_other_units(
    roster: models.Roster, unit_id: int, exclude_roster_unit_id: int | None
) -> dict[int, int]:
    """Ile sztuk każdego CollectionModel jest już użyte w INNYCH oddziałach tej
    rozpiski o tym samym ``unit_id`` (wpisy proxy ``id=null`` nie zużywają puli)."""
    used: dict[int, int] = {}
    for ru in getattr(roster, "roster_units", []) or []:
        if getattr(ru, "unit_id", None) != unit_id:
            continue
        if exclude_roster_unit_id is not None and ru.id == exclude_roster_unit_id:
            continue
        for entry in parse_selection(getattr(ru, "composed_models_json", None)):
            cid = _coerce_int(entry.get("id")) if entry.get("id") is not None else None
            if cid is None:
                continue
            qty = _coerce_int(entry.get("qty")) or 0
            if qty > 0:
                used[cid] = used.get(cid, 0) + qty
    return used


def _ability_keys(unit):
    return {
        ability_link_loadout_key(link): link.ability.type
        for link in getattr(unit, "abilities", []) or []
        if link.ability is not None and link.ability.type in ("active", "aura")
    }


def _resolve_key(raw, valid):
    key = str(raw)
    if key in valid:
        return key
    if ":" not in key:
        variants = [k for k in valid if k.startswith(key + ":")]
        if len(variants) == 1:
            return variants[0]
    return None


def split_classic(db, roster, ru, loadout, count, *, persist=False, cache=None, used=None):
    """Use one server proposal in preview, persistence and migration."""
    require_model_count(count)
    if count <= 0:
        return
    cache = {} if cache is None else cache
    owner_key = (roster.owner_id, ru.unit_id)
    if owner_key not in cache:
        cache[owner_key] = fetch_owned_models(db, *owner_key) if roster.owner_id is not None else []
    admin_key = ("admin", ru.unit_id)
    if admin_key not in cache:
        cache[admin_key] = fetch_admin_patterns(db, ru.unit_id)
    owned = cache[owner_key]
    if used is None:
        used = used_in_other_units(roster, ru.unit_id, ru.id) if owned else {}
    available = {m.id: max(0, m.count - used.get(m.id, 0)) for m in owned}
    history = parse_selection(ru.manual_models_json)
    profiles = []
    rows = derive_composition(ru.unit, loadout, count, owned, available, cache[admin_key], history, profiles)
    if len(profiles) != count:
        raise ValueError(f"Incorrect number of models in unit {ru.id}")
    loadout["_model_loadouts"] = profiles
    if persist:
        ru.composed_models_json = json.dumps(rows, ensure_ascii=False)
        ru.manual_models_json = json.dumps(history, ensure_ascii=False)


def saved_composition(unit, loadout, roster_unit, owned):
    """Retain a snapshot even when a collection item has changed or disappeared."""
    selection = parse_selection(getattr(roster_unit, "composed_models_json", None))
    profiles = loadout.get("_model_loadouts")
    if not isinstance(profiles, list) or len(profiles) != roster_unit.count:
        return selection
    if any(
        not isinstance(model, dict) or not isinstance(model.get(section), dict)
        for model in profiles for section in ("weapons", "active", "aura")
    ):
        return selection
    owned_by_id = {model.id: model for model in owned}
    result = []
    offset = 0
    for entry in selection:
        quantity = _coerce_int(entry.get("qty")) or 0
        if quantity <= 0 or offset + quantity > len(profiles):
            break
        current, size = compose_loadout(unit, [entry], {}, owned_by_id, include_model_loadouts=True)
        if size == quantity and current["_model_loadouts"] == profiles[offset:offset + quantity]:
            result.append(entry)
        else:
            result.extend(profile_proxy(profile) for profile in profiles[offset:offset + quantity])
        offset += quantity
    result.extend(profile_proxy(profile) for profile in profiles[offset:])
    return result


def same_equipment(previous, current, count):
    return target_equipment(previous, count) == target_equipment(current, count)


def fetch_admin_patterns(db: Session, unit_id: int) -> list[models.CollectionModel]:
    """Admin exemplars only contribute anonymous equipment, never identity or stock."""
    return list(db.scalars(
        select(models.CollectionModel)
        .join(models.User, models.CollectionModel.owner_id == models.User.id)
        .where(models.User.is_admin.is_(True), models.CollectionModel.unit_id == unit_id,
               models.CollectionModel.count > 0)
        .options(selectinload(models.CollectionModel.slots))
        .order_by(models.CollectionModel.position, models.CollectionModel.id)
    ))


def derive_composition(unit, current_loadout, count, owned_models, available, admin_models=(), history=(), profiles=None):
    """Derive a deterministic proposal. The caller handles saved manual compositions."""
    require_model_count(count)
    if count <= 0:
        return []
    loadout = current_loadout or {}
    valid = _ability_keys(unit)
    target = target_equipment(loadout, count)
    for section, key in list(target):
        if section != "weapons":
            resolved = _resolve_key(key, valid)
            if resolved and resolved != key:
                target[section, resolved] += target.pop((section, key))

    state = compute_passive_state(unit, loadout)
    traits, links, _ = equipment_context(unit, loadout, state)
    weapon_values, ability_value = equipment_prices(unit, traits, links)
    prices = {
        (section, key): (*weapon_values(key), 0) if section == "weapons" else (0, 0, ability_value(key))
        for section, key in target
    }
    defaults = default_equipment(unit)

    def pattern(cm):
        items = Counter({("weapons", str(w)): n for w, n in _model_base_weapons(cm).items()})
        for raw in _model_ability_keys(cm, base_only=True):
            key = _resolve_key(raw, valid)
            if key:
                items[valid[key], key] += 1
        slots = []
        for slot in sorted(cm.slots, key=lambda slot: slot.id):
            opts = [("weapons", str(w)) for w in sorted(_slot_option_ids(slot))]
            for raw in _slot_option_ability_keys(slot):
                key = _resolve_key(raw, valid)
                if key:
                    opts.append((valid[key], key))
            slots.append((str(slot.id), opts))
        return items, slots

    physical = [
        (m.id, max(0, available.get(m.id, getattr(m, "count", 0))), *pattern(m))
        for m in owned_models
    ]
    templates = [(None, count, base, slots) for _, _, base, slots in physical]
    templates.extend((None, count, *pattern(m)) for m in admin_models)
    stock = {mid: qty for mid, qty, _, _ in physical}
    owned = {model.id: model for model in owned_models}

    def preferences():
        for pref in history:
            entry, profile = pref["entry"], pref["profile"]
            items = target_equipment({**profile, "mode": "total"}, 1)
            mid = entry.get("id")
            physical_entry = None
            if stock.get(mid, 0) > 0 and items <= target:
                rebuilt, size = compose_loadout(unit, [{**entry, "qty": 1}], {}, owned)
                if size and target_equipment(rebuilt, 1) == items:
                    physical_entry = entry
            yield pref, items, physical_entry
            if physical_entry and pref.get("current") is physical_entry:
                stock[mid] -= 1

    return allocate(target, count, prices, defaults, physical, templates, preferences(), profiles)


# ── Faza 2c: grupy wariantów do trybu „Modele" w Stanie Bitewnym ────────────

def composition_groups(
    selection: Iterable[dict[str, Any]],
    owned_by_id: dict[int, models.CollectionModel],
    weapon_names: dict[int, str],
    ability_names: dict[str, str],
    weapon_cost_map: dict[int, float],
    ability_cost_map: dict[str | int, float],
    unit_name: str = "",
) -> list[dict[str, Any]]:
    """Grupuje kompozycję (`parse_selection`) po WARIANCIE (broń + zdolności) do
    widoku „Modele" w Stanie Bitewnym; sortuje **rosnąco po koszcie wariantu**.

    Każda grupa: ``{key, weapons:{str(wid):per_model_cnt}, abilities:[aid],
    summary, count, cost}``. `key` — stabilny podpis wariantu (klucz stanu JS).
    `cost` = Σ broń×koszt + Σ koszt zdolności (do sortowania i zdejmowania
    najtańszego). Izolacja właściciela przez `owned_by_id` (obce id pomijane).
    ``ability_names`` mapuje **pełny klucz zdolności** → nazwa display (z wartością).
    """
    groups: dict[str, dict[str, Any]] = {}
    for entry in selection or []:
        if not isinstance(entry, dict):
            continue
        qty = _coerce_int(entry.get("qty")) or 0
        if qty <= 0:
            continue
        cm_id = _coerce_int(entry.get("id")) if entry.get("id") is not None else None
        entry_label = ""
        if cm_id is not None:
            cm = owned_by_id.get(cm_id)
            if cm is None:
                continue  # obcy/nieznany model — pomijamy (izolacja właściciela)
            weapons = collection_model_effective_weapons(cm, entry.get("mounted"))
            entry_label = (getattr(cm, "label", "") or "").strip()
            # Pełne klucze (z wartością) rozróżniają warianty parametryzowane aur;
            # `abilities` (gołe id) służą kosztowi i mapowaniu przekreśleń (#4).
            display_keys = sorted(_model_ability_keys(cm, entry.get("mounted")))
        else:
            weapons = _weapon_multiset(entry.get("weapons"))
            display_keys = sorted(str(k) for k in entry.get("abilities", []) if isinstance(k, (str, int)))
        bare_ids = sorted({
            b for b in (_coerce_int(dk.split(":", 1)[0]) for dk in display_keys) if b is not None
        })
        key = f"{model_variant_signature(weapons)}#{','.join(display_keys)}"
        grp = groups.get(key)
        if grp is None:
            wparts = []
            for wid in sorted(weapons):
                name = weapon_names.get(wid, f"Broń #{wid}")
                cnt = weapons[wid]
                wparts.append(f"{name} ×{cnt}" if cnt > 1 else name)
            summary = ", ".join(wparts) if wparts else "—"
            aparts = [
                ability_names.get(dk) or f"Zdolność #{dk.split(':', 1)[0]}" for dk in display_keys
            ]
            if aparts:
                summary += " • " + ", ".join(aparts)
            cost = sum(weapon_cost_map.get(w, 0.0) * c for w, c in weapons.items())
            cost += sum(ability_cost_map.get(k, ability_cost_map.get(_coerce_int(k.split(":")[0]), 0.0)) for k in display_keys)
            grp = {
                "key": key,
                "name": entry_label,  # etykieta modelu z Kolekcji (fallback niżej)
                "weapons": {str(w): c for w, c in weapons.items()},
                "abilities": bare_ids,
                "ability_keys": display_keys,
                "summary": summary,
                "count": 0,
                "cost": round(float(cost), 2),
            }
            groups[key] = grp
        elif entry_label and not grp["name"]:
            grp["name"] = entry_label  # pierwsza niepusta etykieta wariantu
        grp["count"] += qty
    result = sorted(groups.values(), key=lambda g: (g["cost"], g["summary"]))
    for g in result:
        if not g["name"]:
            g["name"] = unit_name  # fallback: nazwa oddziału (np. proxy/bez etykiety)
    return result
