# Performance baseline — cost engine

Aktualizuj ten plik po każdej znaczącej zmianie w `app/services/costs.py`,
`app/routers/rosters.py:_internal_roster_unit_quote`, lub w eager-load options
(`_unit_eager_options`).  Reprodukcja:

```bash
make profile ROSTER=10        # full roster
make profile ROSTER=13        # alternatywny roster testowy
```

Wymagania:
- `data/szop.db` (produkcyjna baza — patrz AGENTS.md sekcja "Baza danych").
- `PYTHONIOENCODING=utf-8` (ustawione automatycznie przez Makefile).

---

## Podział na modele i wycena v2.1

Pomiary lokalne w Windows, na kopii SQLite z 9 rozpiskami i 84 oddziałami. Dla każdej operacji podano medianę z czterech powtórzeń po rozgrzewce. Widok obejmuje jedno wywołanie `edit_roster`. Wycena to suma wywołań `quote_roster_unit` dla wszystkich oddziałów rozpiski, z sesją SQLAlchemy otwieraną osobno dla każdego oddziału. Pełny wariant zwraca też ceny elementów. Krótki używa `include_item_costs=false`. Pomiar nie obejmuje sieci. Wejściowe środowisko lokalne i końcowy zestaw zależności FastAPI/Starlette różniły się, dlatego czasy traktuj orientacyjnie.

| Rozpiska | Operacja | Przed (ms) | Po (ms) | SELECT przed → po | SELECT kolekcji po |
|---|---|---:|---:|---:|---:|
| 10 | Widok | 54,9 | 54,8 | 28 → 28 | 0 |
| 10 | Pełna wycena | 208,4 | 204,9 | 225 → 226 | 0 |
| 10 | Krótka wycena | 167,2 | 167,0 | 216 → 216 | 0 |
| 13 | Widok | 56,6 | 57,0 | 28 → 28 | 0 |
| 13 | Pełna wycena | 276,7 | 267,7 | 273 → 273 | 0 |
| 13 | Krótka wycena | 211,8 | 228,5 | 273 → 272 | 0 |

Przy powtórzeniu pomiaru krótka wycena rozpiski 13 zajęła też 213,2 ms. Dla oddziału 174 zmiana liczebności na 2, 25 i 75 modeli wymagała za każdym razem 18 zapytań SELECT, w tym 4 o kolekcje i sloty. Dla oddziału 199 było to 17 i 2. Zapisany podział omija pobranie kolekcji w widoku i podczas wyceny bez zmian. Migracja pobiera wzorce raz na właściciela i jednostkę, a rezerwacje egzemplarzy sumuje w kolejności oddziałów. Ostatnie `init_db()` z migracją kopii trwało 0,36 s.

## Limity wyceny i zapisu oddziału

Pomiar na tej samej kopii rzeczywistej bazy. Cztery uruchomienia w kolejności przed, po, po, przed. Po rozgrzewce zebrano po 14 próbek na wariant i przypadek. Czasy wyceny to sumy czasów obsługi wszystkich jednostek rozpiski. Widok to czas renderowania jednej odpowiedzi `/rosters/{id}`.

| Rozpiska | Przypadek | Przed (ms) | Po (ms) | Zmiana | SELECT przed i po |
|---:|---|---:|---:|---:|---:|
| 10 | Wycena pełna | 349,99 | 347,80 | −0,62% | 227 |
| 10 | Wycena skrócona | 194,18 | 196,27 | +1,08% | 227 |
| 10 | Widok | 63,10 | 63,58 | +0,76% | 28 |
| 13 | Wycena pełna | 385,33 | 387,75 | +0,63% | 277 |
| 13 | Wycena skrócona | 244,59 | 242,47 | −0,87% | 277 |
| 13 | Widok | 67,05 | 67,66 | +0,91% | 28 |

Odpowiedzi JSON wyceny zgodne po kanonizacji kluczy. Wszystkie 84 zapisane oddziały z kopii bazy przechodzą walidację. Kontrola budżetu wykorzystuje istniejące liczniki i zestawy opcji. Pomiary obejmują handler i pracę ORM z nową sesją dla każdego żądania, z wyłączeniem routingu HTTP i pobrania użytkownika.

## Aktualny baseline

**Data:** 2026-10-29, `Rozwoj`, naprawa Transportu Valkyrii.

Kontrola A/B w jednym procesie: kod `HEAD` vs poprawka, te same rozpiski i
loadouty, 7 mierzonych przebiegów po rozgrzewce, naprzemienna kolejność.
Mediany sum czasów dla wszystkich oddziałów:

| Roster | Przed full / badge (ms) | Po full / badge (ms) | Zmiana full / badge |
|---:|---:|---:|---:|
| 10 | 274,1 / 20,8 | 263,4 / 20,1 | −3,9% / −3,7% |
| 13 | 251,6 / 20,5 | 260,2 / 22,1 | +3,4% / +7,5% |

Zero nowych zapytań DB. Transport uwzględnia mobilność pasywną i aktywną;
identyfikatory cech są liczone raz przed pętlą obu ról. Zmiany poniżej progu 20%.

## Historyczny baseline — 2026-08-01

**Data:** 2026-08-01
**Commit:** `Rozwoj` (working tree po synchronizacji SZOP)
**Roster:** 10 (10 oddziałów; mierzone `python scripts/profile_quote.py 10`)

| ru | Nazwa | wpns | abil | full(ms) | badge(ms) |
|---:|---|---:|---:|---:|---:|
| 70 | Leman Russ | 10 | 0 | 42.9 | 2.6 |
| 137 | Chmiera | 6 | 0 | 50.8 | 2.4 |
| 116 | Sentinel | 8 | 1 | 28.3 | 2.2 |
| 71 | Oficer | 4 | 2 | 19.4 | 1.4 |
| 72 | Piechota | 11 | 3 | 15.7 | 1.5 |
| 74 | Oficer szturmowy | 4 | 2 | 13.4 | 1.2 |
| 75 | Szturmowcy | 4 | 1 | 8.0 | 1.0 |
| 138 | Starszy Szczurak | 2 | 2 | 32.1 | 1.9 |
| 117 | Szczuracy | 2 | 3 | 30.3 | 1.8 |
| 139 | Weterani | 11 | 2 | 18.7 | 1.3 |
| **TOTAL** | | | | **259.5** | **17.3** |

Cały zapis rostera (`/update`) z odświeżeniem badge'y mieści się w **<250 ms**
(backend) + opóźnienie sieci. Badge-only refresh per-oddział: ~0.5-2.5 ms.

> **Uwaga:** liczby są wrażliwe na konkretną zawartość rostera. Worst-case
> (Chmiera) ~51 ms wynika z liczby pasywek dynamicznych (transport).
> Przy regresji > 20% — uruchom `make profile` i porównaj sekcję cProfile.

---

## Historia (najnowsze na górze)

### 2026-08-01 — Dwufazowa wycena trafienia z nowego SZOP
- `_weapon_cost` rozdziela modyfikatory szansy trafienia przed i po clampie; bez nowych zapytań i lookupów.
- Roster 10: **259,5 ms full / 17,3 ms badge**. Roster 13: **237,2 ms full / 16,6 ms badge**.
- Historyczny baseline z 2026-07-06 nie był porównywalny z aktualnym środowiskiem i zawartością produkcyjnej bazy. Kontrola A/B w jednym procesie, na tych samych danych (10 przebiegów na oddział): algorytm z `HEAD` 259,6/18,4 ms, nowy 264,3/18,8 ms, czyli **+1,8% full / +2,2% badge** — poniżej progu 20%.

### 2026-07-06 — Cache `_inherited_value` + eliminacja podwójnych wywołań
- `Weapon._inherited_value` buforuje wyniki w `self.__dict__["_iv_cache"]`
  (klucz: `(attr, default)`). Eliminuje ponowne traversale łańcucha parent
  dla tych samych par (weapon, attr) w obrębie jednego quote.
- `weapon_cost_components` i `_mistrzostwo_weapon_cost`: `effective_attacks`
  i `effective_ap` były każdorazowo wywołane 2× (idiom `if x is not None` +
  odczyt wartości). Zastąpione jednym `_ea = getattr(...)`.
- `_inherited_value` calls: 15 360 → 10 240 (−33% count, −95% czas: 0.130 s → 0.006 s).
- `getattr` (builtins): 119 914 → 10 714 (−91%).
- TOTAL full: 467 ms → **196 ms** (−58%); badge TOTAL: 35 ms → **12 ms** (−65%).

### 2026-05-01 — Ekstrakcja weapons.py + abilities.py
- Sekcja 5 wyciągnięta do `abilities.py`, sekcja 6 do `weapons.py`.
- `__init__.py` eksponuje `weapons` i `abilities` submoduły dla monkeypatcha.
- `test_weapon_costs.py` patch target: `_engine._weapon_cost` → `weapons._weapon_cost`.
- Performance bez zmian: total ~334 ms, Chmiera ~74 ms (szum vs. poprzedni baseline).
- Test suite: 143/143 passed.

### 2026-04-30 — Rozbicie costs.py na pakiet
- `app/services/costs.py` → `app/services/costs/{__init__.py, _engine.py, primitives.py}`.
- Sekcja 4 (TRAIT & ABILITY PARSING UTILS) wyciągnięta do `primitives.py`.
- Pozostałe sekcje pozostają w `_engine.py` jako monolit — ekstrakcja
  pozostałych submodułów jest follow-up'em (patrz HANDOFF.md).
- Performance bez zmian: Chmiera 65 ms, Leman Russ 47 ms (różnica w granicach
  noise vs. poprzedni baseline).
- Test suite: 143/143 passed.

### 2026-04-30 — D1 + E2 + E3
- `@lru_cache` na `ability_identifier` i `normalize_name`.
- Hoist role-independent precompute z `_compute_total` do `roster_unit_role_totals`.
- Eliminacja O(N²) `next(...)` lookup w pętli ability.
- Memoizacja `_passive_entries` i `_ability_cost_map` po fingerprint cech.

**Mierzony wpływ (Leman Russ, `include_item_costs=True`):** 4480 ms → **41 ms** (≈110×).
**Worst-case po zmianie (Chmiera):** 55 ms.

### 2026-04-29 — Faza A1 + B1 + B2 (poprzednia runda)
- A1: usunięty duplikat `_internal_roster_unit_quote` w `_roster_unit_export_data` (~400-800 ms na eksport).
- B1: `scheduleRender()` z `requestAnimationFrame` w `app.js` (eliminuje burst-edit jank).
- B2: debounce quote 250 → 400 ms.

**Mierzony wpływ:** `/update` z ~30 s → ~3.5 s (przed dzisiejszą rundą).

---

## Hot paths — czego NIE dotykać bez pomiaru

Każdy z poniższych był diagnozowany przez `cProfile`. Komentarze w kodzie
opisują "co było, dlaczego problem, baseline w ms" — przed zmianą **przeczytaj komentarz**.

| Lokalizacja | Co | Dlaczego krytyczne |
|---|---|---|
| `costs.py:699` `ability_identifier` | `@lru_cache(4096)` | 18 700 wywołań/quote, czysta funkcja. Usunięcie cache = +200 ms/quote. |
| `costs.py:525` `normalize_name` | `@lru_cache(4096)` | Te same prawa, używane też przez ability_identifier. |
| `costs.py:~2126-2185` `roster_unit_role_totals` | Hoisted `_link_by_ability_id`, `_ability_id_to_ident`, `_base_active_set_precomputed` | Były role-independent, ale liczone 2× (warrior + strzelec). Cofnięcie hoist = O(N²) w `_compute_total`. |
| `costs.py:_passive_entries_cache` (closure) | Memoizacja po `tuple(sorted(traits))` | Warrior/strzelec różnią się jedną cechą — drugi wywołanie hituje cache. |
| `costs.py:1862` pętla `passive_deltas` | 2N × `roster_unit_role_totals` per quote | Świadomie pozostawione. Refactor = duże ryzyko. Rozważyć dopiero gdy worst-case > 200 ms. |
| `rosters.py:_internal_roster_unit_quote` | Adapter `RosterUnit -> Unit` dla `calculate_roster_unit_quote` | **Pułapka API:** `calculate_roster_unit_quote` przyjmuje `Unit`, nie `RosterUnit`. Przenieść do `costs.py` przy najbliższym refactorze. |
| `app.js:scheduleRender` (RAF) | Batchuje rendery edytora | Bez tego seria szybkich kliknięć `+/-` = N pełnych przebudów DOM. |
| `app.js` quote debounce 400 ms | `setTimeout` przy auto-save | Krótszy = więcej requestów na backend; dłuższy = laggy badge. |
| `_unit_eager_options` (`rosters.py:58`) | `selectinload(Weapon.parent).selectinload(Weapon.parent)` | **NIE jest duplikatem** — to grandparent loader (`utils.py:207-209`). |

---

## Konwencja `include_item_costs`

Dokumentowana w AGENTS.md (linia 135). Tu — kontekst kosztowy:

| Wartość | Co zwraca | Koszt | Kiedy |
|---|---|---|---|
| `True` | full breakdown z `passive_deltas` | ~10-60 ms / oddział | tylko aktywny edytowany oddział |
| `False` | sam `selected_total` (bez `item_costs`) | ~1-3 ms / oddział | wszystkie pozostałe badge refresh |

Naruszenie reguły (przekazanie `True` w pętli `refreshRosterCostBadges`)
przywróci poprzedni stan: ~14 s na zapis rostera 11-oddziałowego.

---

## Reguły utrzymania

1. **Każda optymalizacja w `costs.py` = komentarz `# Performance: <co było>, <baseline ms>`.**
   Bez tego następna sesja cofnie zmianę przy okazji "porządków".
2. **Po zmianie hot-pathu uruchom `make profile`** i zaktualizuj sekcję "Aktualny baseline".
3. **Regresja > 20%** — zatrzymaj się, zdiagnozuj cProfile, opisz w `HANDOFF.md`.
4. **Nowy `roster_unit_role_totals` caller** = oceń, czy potrzebuje
   `include_item_costs=True`. Domyślnie `False`.

## 2026-11-18 — lokalizacja PL/EN

Kopia rzeczywistej bazy, bez zmiany źródłowej bazy. A/B w jednym procesie:
formatery katalogu z HEAD vs nowe formatery domyślne PL; 7 pomiarów po rozgrzewce,
naprzemienna kolejność. Payloady quote identyczne.

| Rozpiska | Full przed / po (ms) | Badge przed / po (ms) | Dodatkowe SELECT |
|---|---|---|---|
| 10 | 149,54 / 149,60 (+0,0%) | 11,29 / 10,84 (−4,0%) | 0 |
| 13 | 143,34 / 140,29 (−2,1%) | 10,31 / 10,53 (+2,2%) | 0 |

Pełny HTTP widoku rozpiski, mediana 5 pomiarów po rozgrzewce:
10: PL 64,4 ms / EN 69,0 ms (+7,1%); 13: PL 65,4 ms / EN 72,4 ms (+10,7%).
Po 29 SELECT w obu językach. Słownik JS osobno, cache z wersją treści,
0 zapytań DB; polska prezentacja omija kopiowanie struktur payloadu.
