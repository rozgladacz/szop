"""Deterministic equipment allocation. All prices are raw, before group modifiers."""
from collections import Counter

from .budget import require_equipment_count, require_model_count

SECTIONS = ("weapons", "active", "aura")


def target_equipment(loadout, count):
    multiplier = 1 if loadout.get("mode") == "total" else count
    target = Counter()
    for section in SECTIONS:
        for key, raw in (loadout.get(section) or {}).items():
            try:
                quantity = int(raw)
            except (ValueError, TypeError, OverflowError):
                continue
            if quantity > 0:
                target[section, str(key)] += quantity * multiplier
    require_equipment_count(target.total())
    return target


def _ability_id(item):
    return item[1].partition(":")[0]


def profile_proxy(profile):
    return {
        "id": None,
        "qty": 1,
        "weapons": profile["weapons"],
        "abilities": [
            int(key) if key.isdecimal() else key
            for section in ("active", "aura")
            for key, n in profile[section].items()
            for _ in range(n)
        ],
    }


def equipment_profile(items):
    result = {section: {} for section in SECTIONS}
    for (section, key), qty in sorted(items.items()):
        result[section][key] = qty
    return result


def selection_key(entry):
    """Match a visible model variant independently of row order or quantity."""
    if entry.get("id") is not None:
        return (entry["id"], tuple(sorted((entry.get("mounted") or {}).items())))
    return (None, tuple(sorted((entry.get("weapons") or {}).items())),
            tuple(sorted(map(str, entry.get("abilities", [])))))


def allocate(target, count, prices, defaults, physical=(), templates=(), manual=(), profiles=None):
    """Fill physical, catalog proxy, default and empty slots, then distribute residue."""
    require_model_count(count)
    if count <= 0:
        return []
    remaining = target.copy()
    require_equipment_count(remaining.total())
    rows = []
    zero = (0, 0, 0)

    def value(item):
        return prices.get(item, zero)

    def totals(items):
        return [sum(value(k)[i] * n for k, n in items.items()) for i in range(3)]

    def priority(item):
        melee, ranged, special = value(item)
        if item[0] != "weapons":
            return (3, -special, item)
        if ranged == 0:
            return (0, -melee, item)
        if melee:
            return (1, -melee, item)
        return (2, -ranged, item)

    # Reconsider even previously skipped preferences, one copy at a time.
    used = Counter()
    for preference, items, entry in manual:
        preference["current"] = None
        if len(rows) == count or not items <= remaining:
            continue
        remaining.subtract(items)
        if entry is not None:
            used[entry["id"]] += 1
        preference["current"] = entry
        rows.append([items, totals(items), entry, preference])

    # Reserve base gear before choosing optional magnetised items.
    supply = Counter()
    slots_left = count - len(rows)
    pool = []
    for mid, qty, base, sockets in physical:
        available = max(0, qty - used[mid])
        if not available or not base <= remaining:
            continue
        copies = min([available, slots_left] + [(remaining[k] - supply[k]) // n for k, n in base.items()])
        reserved = Counter({k: n * copies for k, n in base.items()})
        pool.append((mid, available, base, sockets, reserved))
        supply.update(reserved)
        slots_left -= copies

    def fit(pattern, reserve):
        mid, qty, base, slots = pattern
        if not qty or not base <= remaining:
            return None
        abilities = [_ability_id(k) for k in base if k[0] != "weapons" for _ in range(base[k])]
        if len(abilities) != len(set(abilities)):
            return None
        items = base.copy()
        mounted = {}
        used = set(abilities)
        for sid, options in sorted(slots, key=lambda slot: len(slot[1])):
            choices = [
                k for k in options if remaining[k] > max(items[k], reserve[k])
                and (k[0] == "weapons" or _ability_id(k) not in used)
            ]
            mounted[sid] = None
            if choices:
                item = min(choices, key=lambda k: (-sum(value(k)), k))
                items[item] += 1
                if item[0] == "weapons":
                    mounted[sid] = int(item[1])
                else:
                    used.add(_ability_id(item))
                    mounted[sid] = "a:" + item[1]
        if not items and (mid is None or any(remaining.values())):
            return None
        return items, mounted

    def take(items, qty, entry=None):
        for item, amount in items.items():
            remaining[item] -= amount * qty
        for _ in range(qty):
            rows.append([items.copy(), totals(items), entry, None])

    # Collection order is authoritative. Refit sockets for each remaining batch.
    def fill(mid, qty, base, sockets, reserve):
        while qty and len(rows) < count:
            candidate = fit((mid, qty, base, sockets), reserve)
            if not candidate:
                break
            items, mounted = candidate
            copies = min(count - len(rows), qty, *(remaining[k] // n for k, n in items.items()))
            entry = {"id": mid} if mid is not None else None
            if entry is not None and mounted:
                entry["mounted"] = mounted
            take(items, copies, entry)
            qty -= copies
            if not sockets:
                break
            reserve = reserve - Counter({k: n * copies for k, n in base.items()})

    for mid, qty, base, sockets, reserved in pool:
        fill(mid, qty, base, sockets, supply)
        supply.subtract(reserved)
    for _, qty, base, sockets in templates:
        if len(rows) == count:
            break
        fill(None, qty, base, sockets, Counter())

    default_ids = [_ability_id(k) for k in defaults if k[0] != "weapons" for _ in range(defaults[k])]
    if defaults and len(rows) < count and len(default_ids) == len(set(default_ids)):
        qty = min(count - len(rows), *(remaining[k] // n for k, n in defaults.items()))
        take(defaults, qty)
    take(Counter(), count - len(rows))

    for item in sorted(remaining, key=priority):
        if not remaining[item]:
            continue
        category = priority(item)[0]
        order = ((0, 1, 2), (0, 1, 2), (1, 0, 2), (2, 1, 0))[category]

        def rank(row):
            items, costs, physical_entry, _ = row
            duplicate = category == 3 and any(
                k[0] != "weapons" and _ability_id(k) == _ability_id(item) for k in items
            )
            return (duplicate, *(costs[i] for i in order), physical_entry is not None)

        for _ in range(remaining[item]):
            row = min(rows, key=rank)
            row[2] = None
            row[0][item] += 1
            for i, amount in enumerate(value(item)):
                row[1][i] += amount

    merged = {}
    grouped_profiles = {}
    for items, _, entry, preference in rows:
        result = entry or profile_proxy(equipment_profile(items))
        if preference is not None:
            preference["current"] = result
        signature = selection_key(result)
        if signature not in merged:
            merged[signature] = {**result, "qty": 0}
            if profiles is not None:
                grouped_profiles[signature] = equipment_profile(items)
        merged[signature]["qty"] += 1
    if profiles is not None:
        for key, row in merged.items():
            profiles.extend([grouped_profiles[key]] * row["qty"])
    return list(merged.values())
