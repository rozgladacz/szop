from __future__ import annotations

import base64
import binascii
import io
import textwrap
from datetime import datetime
import zlib
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from ..templating import Jinja2Templates
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from .. import models
from ..data.abilities import ABILITY_DEFINITIONS
from ..db import get_db
from ..i18n import language_for, translate
from ..services.ability_presentation import ability_label, export_entries, localize_spells
from ..paths import TEMPLATES_DIR
from ..pdf_font_data import PDF_FONT_DATA
from ..security import get_current_user
from ..services import collection_match, costs, utils
from ..services.roster_grouping import group_roster_items
from .rosters import (
    _classification_map,
    _ensure_roster_view_access,
    _roster_unit_export_data,
    _roster_unit_loadout,
)

router = APIRouter(prefix="/rosters", tags=["export"])
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

_ABILITY_DESC_MAP: dict[str, str] = {defn.name: defn.description for defn in ABILITY_DEFINITIONS if defn.description}

PDF_BASE_FONT = "DejaVuSans"
PDF_BOLD_FONT = "DejaVuSans-Bold"
PDF_ITALIC_FONT = "DejaVuSans"
_PDF_FONTS_REGISTERED = False
_PDF_FONT_BYTES: dict[str, bytes] = {}


def _army_spell_entries(
    roster: models.Roster, unit_entries: list[dict[str, object]]
) -> list[dict[str, object]]:
    army = getattr(roster, "army", None)
    if not army:
        return []
    has_mag = False
    for entry in unit_entries:
        slugs = entry.get("active_slugs") if isinstance(entry, dict) else None
        if not slugs:
            continue
        for slug in slugs:
            if str(slug).strip().casefold() == "mag":
                has_mag = True
                break
        if has_mag:
            break
    if not has_mag:
        return []
    spells = getattr(army, "spells", []) or []
    result: list[dict[str, object]] = []
    for spell in spells:
        payload = getattr(spell, "export_payload", None)
        if not payload:
            continue
        label = (payload.get("label") or "").strip()
        if not label:
            continue
        entry = {
            "cost": int(payload.get("cost") or 0),
            "difficulty": int(payload.get("difficulty") or 4),
            "kind": getattr(spell, "kind", "ability"),
            "base_label": spell.base_display_label,
            "custom_name": spell.normalized_custom_name,
            "value": spell.ability_value,
            "label": label,
            "description": (payload.get("description") or "").strip(),
        }
        result.append(entry)
    return result


def _army_rule_labels(army: models.Army | None) -> list[str]:
    labels: list[str] = []
    for entry in costs.army_rules(army=army):
        if not isinstance(entry, dict):
            continue
        slug = str(entry.get("slug") or "").strip()
        if not slug or slug.startswith(utils.ARMY_RULE_OFF_PREFIX):
            continue
        label = entry.get("label") or entry.get("value") or slug
        text = str(label).strip()
        if text:
            labels.append(text)
    return labels


def _apply_melee_fighting_defaults(
    anchor_unit: models.Unit | None, group_members: list[dict[str, Any]]
) -> None:
    """Set ``melee_fighting_default`` on each battle-group member (mutates in
    place). Default = dolny limit crowdingu (limit1) z rozmiaru podstawki
    BAZOWEGO oddziału (ten sam anchor co znizka grupowa w rosters.py's
    _classification_map), clamped do faktycznej liczebności członka.
    Dołączeni bohaterowie dziedziczą limit bazowego oddziału, nie własny
    base_size."""
    anchor_limit1, _ = costs.base_size_melee_limits(getattr(anchor_unit, "base_size", None))
    for member in group_members:
        member_count = int(member.get("count") or 0)
        member["melee_fighting_default"] = min(anchor_limit1, member_count) if member_count > 0 else 0


def _army_rule_detail(army: models.Army | None) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    for entry in costs.army_rules(army=army):
        if not isinstance(entry, dict):
            continue
        slug = str(entry.get("slug") or "").strip()
        if not slug or slug.startswith(utils.ARMY_RULE_OFF_PREFIX):
            continue
        label = entry.get("label") or entry.get("value") or slug
        text = str(label).strip()
        if text:
            result.append({"label": text, "description": str(entry.get("description") or "").strip()})
    return result


def _ensure_pdf_fonts() -> None:
    global _PDF_FONTS_REGISTERED
    if _PDF_FONTS_REGISTERED:
        return
    def _font_bytes(font_name: str) -> bytes:
        cached = _PDF_FONT_BYTES.get(font_name)
        if cached is not None:
            return cached
        encoded = PDF_FONT_DATA.get(font_name)
        if not encoded:
            raise HTTPException(
                status_code=500,
                detail="Brak zdefiniowanych danych czcionki wymaganej do eksportu PDF.",
            )
        try:
            compressed = base64.b64decode(encoded)
            raw = zlib.decompress(compressed)
        except (binascii.Error, zlib.error):
            raise HTTPException(
                status_code=500,
                detail="Nie udało się przygotować czcionek dla eksportu PDF.",
            )
        _PDF_FONT_BYTES[font_name] = raw
        return raw

    regular_bytes = _font_bytes(PDF_BASE_FONT)
    bold_bytes = _font_bytes(PDF_BOLD_FONT)
    registered = set(pdfmetrics.getRegisteredFontNames())
    if PDF_BASE_FONT not in registered:
        pdfmetrics.registerFont(TTFont(PDF_BASE_FONT, io.BytesIO(regular_bytes)))
    if PDF_BOLD_FONT not in registered:
        pdfmetrics.registerFont(TTFont(PDF_BOLD_FONT, io.BytesIO(bold_bytes)))
    pdfmetrics.registerFontFamily(
        PDF_BASE_FONT,
        normal=PDF_BASE_FONT,
        bold=PDF_BOLD_FONT,
        italic=PDF_ITALIC_FONT,
        boldItalic=PDF_BOLD_FONT,
    )
    _PDF_FONTS_REGISTERED = True


def _load_roster_for_export(db: Session, roster_id: int) -> models.Roster | None:
    stmt = (
        select(models.Roster)
        .where(models.Roster.id == roster_id)
        .options(
            selectinload(models.Roster.roster_units).options(
                selectinload(models.RosterUnit.unit).options(
                    selectinload(models.Unit.weapon_links)
                    .selectinload(models.UnitWeapon.weapon)
                    .selectinload(models.Weapon.parent)
                    .selectinload(models.Weapon.parent),
                    selectinload(models.Unit.default_weapon)
                    .selectinload(models.Weapon.parent)
                    .selectinload(models.Weapon.parent),
                    selectinload(models.Unit.abilities).selectinload(
                        models.UnitAbility.ability
                    ),
                    selectinload(models.Unit.army),
                )
            ),
            selectinload(models.Roster.army).options(
                selectinload(models.Army.spells),
                selectinload(models.Army.unit_groups),
            ),
        )
    )
    return db.scalars(stmt).one_or_none()


def _export_quality(entry: dict[str, Any], language: str) -> str | int:
    quality = entry.get("quality", "-")
    shooting = entry.get("shooting_quality", quality)
    fighting = entry.get("fighting_quality", quality)
    if quality == shooting == fighting:
        return quality
    return (
        f"{quality} ({translate('Strzelanie', language)} {shooting}, "
        f"{translate('Walka wręcz', language)} {fighting})"
    )


def _export_roster_unit_entries(
    db: Session, roster: models.Roster, *, loadouts=None
) -> list[dict[str, Any]]:
    unit_cache: dict[int, dict[str, Any]] = {}
    if loadouts is None:
        loadouts = {}
    for roster_unit in roster.roster_units:
        unit_id = getattr(roster_unit, "id", None)
        if unit_id is None:
            continue
        loadouts[unit_id] = _roster_unit_loadout(roster_unit)
    classifications, totals_by_id = _classification_map(
        roster.roster_units, loadouts
    )
    entries: list[dict[str, Any]] = []
    for roster_unit in roster.roster_units:
        unit_id = getattr(roster_unit, "id", None)
        entries.append(
            _roster_unit_export_data(
                roster_unit,
                unit_cache=unit_cache,
                loadout_override=loadouts.get(unit_id),
                classification=classifications.get(unit_id),
                totals=totals_by_id.get(unit_id),
            )
        )
    return entries


@router.get("/{roster_id}/print", response_class=HTMLResponse)
def roster_print(
    roster_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user(optional=True)),
):
    if not current_user:
        return RedirectResponse(url="/auth/login", status_code=303)
    roster = _load_roster_for_export(db, roster_id)
    if not roster:
        raise HTTPException(status_code=404)
    _ensure_roster_view_access(roster, current_user)

    roster_items = _export_roster_unit_entries(db, roster)
    total_cost = round(sum(item["total_cost"] for item in roster_items), 2)
    roster_groups = group_roster_items(roster_items, roster.army)
    total_cost_rounded = utils.round_points(total_cost)
    spell_entries = _army_spell_entries(roster, roster_items)
    army_rules = _army_rule_labels(getattr(roster, "army", None))
    return templates.TemplateResponse(
        "roster_print.html",
        {
            "request": request,
            "user": current_user,
            "roster": roster,
            "roster_items": roster_items,
            "roster_groups": roster_groups,
            "total_cost": total_cost,
            "total_cost_rounded": total_cost_rounded,
            "generated_at": datetime.utcnow(),
            "spell_entries": spell_entries,
            "army_rules": army_rules,
        },
    )


@router.get("/{roster_id}/battle-state", response_class=HTMLResponse)
def roster_battle_state(
    roster_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user(optional=True)),
):
    if not current_user:
        return RedirectResponse(url="/auth/login", status_code=303)
    roster = _load_roster_for_export(db, roster_id)
    if not roster:
        raise HTTPException(status_code=404)
    _ensure_roster_view_access(roster, current_user)

    loadouts = {}
    roster_items = _export_roster_unit_entries(db, roster, loadouts=loadouts)
    total_cost = round(sum(item["total_cost"] for item in roster_items), 2)
    for entry in roster_items:
        for weapon in entry.get("weapon_details", []) or []:
            weapon["range_int"] = costs.normalize_range_value(weapon.get("range"))
            traits_raw = weapon.get("traits") or ""
            weapon["traits_list"] = [
                t.strip() for t in traits_raw.split(",") if t and t.strip()
            ]
    # 2c: rozwiń kompozycję oddziałów komponowanych na grupy wariantów (tryb
    # „Modele"). Musi być PRZED budową grup — modes potrzebują collection_groups.
    composed_entries = [
        e for e in roster_items
        if getattr(e.get("instance"), "composed_models_json", None)
        or loadouts.get(e["instance"].id, {}).get("_model_loadouts")
    ]
    if composed_entries:
        composed_unit_ids = {e["instance"].unit_id for e in composed_entries}
        owned_rows = (
            db.execute(
                select(models.CollectionModel)
                .where(
                    models.CollectionModel.owner_id == roster.owner_id,
                    models.CollectionModel.unit_id.in_(composed_unit_ids),
                )
                .options(selectinload(models.CollectionModel.slots))
            )
            .scalars()
            .unique()
            .all()
        )
        owned_by_unit: dict[int, dict[int, models.CollectionModel]] = {}
        for cm in owned_rows:
            owned_by_unit.setdefault(cm.unit_id, {})[cm.id] = cm
        # Mapy nazw/kosztów zależą tylko od Unit — licz raz na unit_id (kilka
        # oddziałów tego samego typu może być komponowanych).
        unit_maps: dict[int, tuple[dict, dict, dict]] = {}
        for entry in composed_entries:
            ru = entry["instance"]
            unit = ru.unit
            cached = unit_maps.get(unit.id)
            if cached is None:
                traits = costs.split_traits(getattr(unit, "flags", "") or "")
                cached = (
                    collection_match.unit_ability_display(unit),
                    {
                        int(link.weapon_id): costs.weapon_cost(link.weapon, unit.quality, traits)
                        for link in getattr(unit, "weapon_links", []) or []
                        if link.weapon_id is not None and link.weapon is not None
                    },
                    {
                        costs.ability_link_loadout_key(link): costs.ability_cost(link, traits, toughness=unit.toughness)
                        for link in getattr(unit, "abilities", []) or []
                        if link.ability_id is not None and link.ability is not None
                    },
                )
                unit_maps[unit.id] = cached
            ability_names, weapon_cost_map, ability_cost_map = cached
            weapon_names = {
                int(w["weapon_id"]): w["name"]
                for w in entry.get("weapon_details", []) or []
                if w.get("weapon_id") is not None
            }
            entry["collection_groups"] = collection_match.composition_groups(
                collection_match.saved_composition(
                    unit, loadouts[ru.id], ru, owned_by_unit.get(unit.id, {}).values(),
                ),
                owned_by_unit.get(unit.id, {}),
                weapon_names, ability_names, weapon_cost_map, ability_cost_map,
                unit_name=unit.name,
            )

    roster_groups = group_roster_items(roster_items, roster.army)
    army_rules_detail = _army_rule_detail(getattr(roster, "army", None))
    ability_descriptions: dict[str, str] = dict(_ABILITY_DESC_MAP)
    army_rule_labels: list[str] = [r["label"] for r in army_rules_detail]
    army_has_zemsta = any("Zemsta" in lbl for lbl in army_rule_labels)
    for entry in roster_items:
        ability_descriptions.update(entry.get("active_descs") or {})
        ability_descriptions.update(entry.get("aura_descs") or {})
        passive_labels: list[str] = entry.get("passive_labels") or []
        has_zemsta = army_has_zemsta or any("Zemsta" in lbl for lbl in passive_labels)
        entry["show_wounds"] = (
            ((entry.get("toughness") or 1) > 1)
            or has_zemsta
            or bool(entry.get("is_hero"))
        )
        entry["show_models"] = (entry.get("count") or 0) > 1 or bool(entry.get("is_hero"))
        # Max wounds = unit toughness (not models × toughness). Frontend may
        # display values exceeding max (e.g. 9/6) without clamping.
        entry["max_wounds"] = int(entry.get("toughness") or 1)

    # Build battle groups: a non-hero parent + its attached heroes share one
    # frame in Stan bitewny. Lone units form single-member groups.
    by_id: dict[int, dict[str, Any]] = {}
    for entry in roster_items:
        ru = entry.get("instance")
        ru_id = getattr(ru, "id", None) if ru is not None else None
        if ru_id is None:
            continue
        by_id[int(ru_id)] = entry

    heroes_by_parent: dict[int, list[dict[str, Any]]] = {}
    standalone_anchor_ids: list[int] = []
    for entry in roster_items:
        ru = entry.get("instance")
        ru_id = getattr(ru, "id", None) if ru is not None else None
        if ru_id is None:
            continue
        parent_id = entry.get("parent_roster_unit_id")
        if parent_id is not None and int(parent_id) in by_id:
            heroes_by_parent.setdefault(int(parent_id), []).append(entry)
            entry["group_id"] = int(parent_id)
        else:
            entry["group_id"] = int(ru_id)
            standalone_anchor_ids.append(int(ru_id))

    def _mode_keys(entry: dict[str, Any]) -> list[str]:
        keys: set[str] = {"equipment", "melee"}
        for weapon in entry.get("weapon_details", []) or []:
            range_val = weapon.get("range_int") or 0
            if range_val and int(range_val) > 0:
                keys.add(f"ranged:{int(range_val)}")
        return sorted(
            keys,
            key=lambda k: (
                0 if k == "equipment" else (1 if k == "melee" else 2),
                int(k.split(":", 1)[1]) if k.startswith("ranged:") else 0,
            ),
        )

    battle_groups: list[dict[str, Any]] = []
    for entry in roster_items:
        ru = entry.get("instance")
        ru_id = getattr(ru, "id", None) if ru is not None else None
        if ru_id is None or int(ru_id) not in standalone_anchor_ids:
            continue
        attached = sorted(
            heroes_by_parent.get(int(ru_id), []),
            key=lambda h: getattr(h.get("instance"), "position", 0) or 0,
        )
        group_members = attached + [entry]
        _apply_melee_fighting_defaults(getattr(ru, "unit", None), group_members)

        mode_set: set[str] = set()
        for member in group_members:
            for key in _mode_keys(member):
                mode_set.add(key)
            if member.get("collection_groups"):
                mode_set.add("models")  # tryb „Modele" gdy oddział komponowany
        modes_ordered = sorted(
            mode_set,
            key=lambda k: (
                0 if k == "equipment" else (1 if k == "models" else (2 if k == "melee" else 3)),
                int(k.split(":", 1)[1]) if k.startswith("ranged:") else 0,
            ),
        )
        battle_groups.append(
            {
                "group_id": int(ru_id),
                "parent": entry,
                "heroes": attached,
                "members": group_members,
                "modes": modes_ordered,
                "show_wounds_any": any(m.get("show_wounds") for m in group_members),
            }
        )

    spell_entries = _army_spell_entries(roster, roster_items)
    mage_group_ids: list[int] = []
    if spell_entries:
        for entry in roster_items:
            slugs = entry.get("active_slugs") or []
            if any(str(s).strip().casefold() == "mag" for s in slugs):
                gid = entry.get("group_id")
                if gid is not None and int(gid) not in mage_group_ids:
                    mage_group_ids.append(int(gid))

    return templates.TemplateResponse(
        "roster_battle_state.html",
        {
            "request": request,
            "user": current_user,
            "roster": roster,
            "roster_items": roster_items,
            "roster_groups": roster_groups,
            "battle_groups": battle_groups,
            "total_cost_rounded": utils.round_points(total_cost),
            "army_rules_detail": army_rules_detail,
            "ability_descriptions": ability_descriptions,
            "spell_entries": spell_entries,
            "mage_group_ids": mage_group_ids,
        },
    )


@router.get("/{roster_id}/export/lista", response_class=HTMLResponse)
def roster_export_list(
    roster_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user(optional=True)),
):
    if not current_user:
        return RedirectResponse(url="/auth/login", status_code=303)
    roster = _load_roster_for_export(db, roster_id)
    if not roster:
        raise HTTPException(status_code=404)
    _ensure_roster_view_access(roster, current_user)

    entries = _export_roster_unit_entries(db, roster)
    total_cost = round(sum(entry["total_cost"] for entry in entries), 2)
    total_cost_rounded = utils.round_points(total_cost)

    spell_entries = _army_spell_entries(roster, entries)
    army_rules = _army_rule_labels(getattr(roster, "army", None))

    return templates.TemplateResponse(
        "export/lista.html",
        {
            "request": request,
            "user": current_user,
            "roster": roster,
            "entries": entries,
            "total_cost": total_cost,
            "total_cost_rounded": total_cost_rounded,
            "generated_at": datetime.utcnow(),
            "spell_entries": spell_entries,
            "army_rules": army_rules,
        },
    )


@router.get("/{roster_id}/pdf")
def roster_pdf(
    roster_id: int,
    request: Request = None,
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user(optional=True)),
):
    if not current_user:
        return RedirectResponse(url="/auth/login", status_code=303)
    roster = _load_roster_for_export(db, roster_id)
    if not roster:
        raise HTTPException(status_code=404)
    _ensure_roster_view_access(roster, current_user)

    generated_at = datetime.utcnow()
    roster_items = _export_roster_unit_entries(db, roster)
    total_cost = round(sum(item["total_cost"] for item in roster_items), 2)
    total_cost_rounded = utils.round_points(total_cost)
    spell_entries = _army_spell_entries(roster, roster_items)
    army_rules = _army_rule_labels(getattr(roster, "army", None))

    language = language_for(request) if request is not None else getattr(current_user, 'preferred_language', None) or 'pl'
    t = lambda text: translate(text, language)
    if language == 'en':
        roster_items = export_entries(roster_items, language)
        army_rules = [ability_label(label, language) for label in army_rules]
        spell_entries = localize_spells(spell_entries, language)

    _ensure_pdf_fonts()

    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    width, height = A4

    y = height - 50
    line_height = 12
    margin = 60

    def wrap_line(text: str, width_limit: int = 110) -> list[str]:
        if not text:
            return [""]
        wrapped = textwrap.wrap(text, width=width_limit)
        return wrapped or [text]

    def draw_page_header() -> None:
        nonlocal y
        pdf.setFont(PDF_BOLD_FONT, 14)
        pdf.drawString(40, y, f"{t('Rozpiska')}: {roster.name}")
        y -= 16
        pdf.setFont(PDF_BASE_FONT, 10)
        army_name = roster.army.name if roster.army else "---"
        pdf.drawString(40, y, f"{t('Armia')}: {army_name}")
        y -= 14
        pdf.drawString(40, y, f"{t('Suma punktów:')} {total_cost_rounded} {t('pkt')} | {t('Wygenerowano:')} {generated_at.strftime('%Y-%m-%d %H:%M')} UTC")
        y -= 14
        if army_rules:
            rule_line = f"{t('Zasady armii')}: {', '.join(army_rules)}"
            for segment in wrap_line(rule_line):
                pdf.drawString(40, y, segment)
                y -= 14
        y -= 4
        pdf.setFont(PDF_BASE_FONT, 10)

    draw_page_header()

    for item in roster_items:
        name = item.get("custom_name") or item.get("unit_name") or "Jednostka"
        rounded_cost = item.get("rounded_total_cost")
        if rounded_cost is None:
            rounded_cost = utils.round_points(item.get("total_cost"))
        header_line = f"{name} × {item.get('count', 0)} ({t('Koszt')}: {rounded_cost} {t('pkt')})"
        line_specs: list[tuple[str, float, int, str]] = [
            (PDF_BOLD_FONT, 11, 40, header_line)
        ]
        if item.get("custom_name"):
            base_line = f"{t('Jednostka bazowa:')}  {item.get('unit_name') or '-'}"
            line_specs.append((PDF_BASE_FONT, 10, 40, base_line))
        stats_line = (
            f"{t('Jakość')}: {_export_quality(item, language)} | "
            f"{t('Obrona')}: {item.get('defense', '-')} | "
            f"{t('Wytrzymałość')}: {item.get('toughness', '-')}"
        )
        line_specs.append((PDF_BASE_FONT, 10, 40, stats_line))
        ability_sections: list[tuple[str, list[str]]] = []
        if item.get("passive_labels"):
            ability_sections.append((t("Pasywne"), item["passive_labels"]))
        if item.get("active_labels"):
            ability_sections.append((t("Aktywne"), item["active_labels"]))
        if item.get("aura_labels"):
            ability_sections.append((t("Aury"), item["aura_labels"]))

        if ability_sections:
            line_specs.append((PDF_BASE_FONT, 10, 40, t("Zdolności:")))
            for label, values in ability_sections:
                base = f"{label}: {', '.join(values)}"
                for segment in wrap_line(base):
                    line_specs.append((PDF_BASE_FONT, 10, 50, segment))

        line_specs.append((PDF_BASE_FONT, 10, 40, t("Uzbrojenie:")))

        for weapon in item.get("weapon_details", []):
            weapon_name = weapon.get("name") or "Broń"
            count = weapon.get("count") or 0
            range_value = weapon.get("range") or "-"
            attacks = weapon.get("attacks") or "-"
            ap_value = weapon.get("ap") if weapon.get("ap") is not None else "-"
            traits = weapon.get("traits") or "-"
            weapon_line = (
                f"- {weapon_name} × {count} | {t('Z:')} {range_value} | "
                f"{t('Ataki')}: {attacks} | S: {ap_value} | {t('Cechy')}: {traits}"
            )
            for segment in wrap_line(weapon_line):
                line_specs.append((PDF_BASE_FONT, 10, 50, segment))

        required_space = line_height * (len(line_specs) + 1)
        if y - required_space < margin:
            pdf.showPage()
            y = height - 50
            draw_page_header()

        for font_name, font_size, x_offset, text in line_specs:
            pdf.setFont(font_name, font_size)
            pdf.drawString(x_offset, y, text)
            y -= line_height
        y -= 6

    if spell_entries:
        required_space = line_height * (len(spell_entries) + 2)
        if y - required_space < margin:
            pdf.showPage()
            y = height - 50
            draw_page_header()
        pdf.setFont(PDF_BOLD_FONT, 12)
        pdf.drawString(margin, y, t("Lista zaklęć"))
        y -= 16
        pdf.setFont(PDF_BASE_FONT, 10)
        for spell in spell_entries:
            label = spell.get("label") or ""
            cost_text = spell.get("cost")
            prefix = f"{cost_text}: " if cost_text not in (None, "") else ""
            line = f"{prefix}{label}".strip()
            segments = wrap_line(line)
            for segment in segments:
                if y - line_height < margin:
                    pdf.showPage()
                    y = height - 50
                    draw_page_header()
                    pdf.setFont(PDF_BASE_FONT, 10)
                pdf.drawString(margin, y, segment)
                y -= line_height
        y -= 6

    pdf.showPage()
    pdf.save()
    buffer.seek(0)

    headers = {"Content-Disposition": f"attachment; filename=roster_{roster_id}.pdf"}
    return Response(buffer.getvalue(), media_type="application/pdf", headers=headers)
