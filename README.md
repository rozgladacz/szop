# SZOP - Kreator armii

Serwerowa aplikacja FastAPI do budowania armii w systemie **SZOP (Szybkie Zasady Ogólnych Potyczek)** — autorskim systemie inspirowanym One Page Rules. Projekt zawiera backend z szablonami Jinja2, podstawową autoryzacją sesyjną, przykładowymi danymi i mechanizmem kalkulacji kosztów jednostek.

---

## Kalkulator offline

Do instalacji potrzebujesz internetu i Pythona 3.13. Pobierz [kod SZOP](https://github.com/rozgladacz/szop) przez **Code → Download ZIP**, rozpakuj archiwum i otwórz terminal w katalogu z plikiem `requirements.txt`.

W Windows PowerShell wykonaj kolejno

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8001
```

W Linuksie i macOS użyj `python3` do utworzenia środowiska i `.venv/bin/python` w dwóch kolejnych poleceniach.

Otwórz [lokalny kalkulator](http://127.0.0.1:8001/) w przeglądarce. Przy pierwszym uruchomieniu offline aplikacja tworzy konto `admin` z hasłem `admin`. W zakładce **Użytkownicy** od razu zmień to hasło.

Nowa instalacja zawiera pięć publicznych armii i po jednym przykładowym patrolu do 1000 pkt. Możesz skopiować patrol i dostosować go do swoich modeli. Baza startowa nie zawiera kont, haseł ani prywatnych rozpisek. Aplikacja używa jej tylko wtedy, gdy lokalny plik bazy jeszcze nie istnieje.

Kolejnym razem wystarczy ostatnie polecenie. Kalkulator i jego interfejs działają bez internetu. Dane zapisują się w `data/szop.db` na tym komputerze i nie synchronizują się z serwerem SZOP. Aby zakończyć pracę, wciśnij Ctrl+C w terminalu.

Pozostaw adres `127.0.0.1` i nie przekierowuj portu na routerze. Wdrożenie publiczne wymaga [osobnej konfiguracji](DEPLOY.md).

### Odtworzenie bazy startowej przez opiekuna projektu

Zmień [publiczny katalog](scripts/starter_catalog.json) lub składy patroli w [generatorze](scripts/build_starter.py). Pierwszy wiersz każdej tabeli w katalogu podaje nazwy pól. Broń bez własnej nazwy dziedziczy ją po broni nadrzędnej. Po przeglądzie danych uruchom w katalogu projektu z zainstalowanymi zależnościami deweloperskimi

```bash
python -m scripts.build_starter
python -m pytest -q tests/test_starter.py tests/test_strategic_cards.py
```

Generator tworzy od zera `seeds/szop.db.seed` z katalogu, definicji SZOP i przykładowych składów. Koszty i wyposażenie wyznacza kalkulator. Generator nie pobiera rekordów z `data/szop.db`. Nigdy nie zastępuj pliku startowego kopią bazy graczy. Nowe wydanie nie usuwa wcześniejszych kopii z historii Git, archiwów ani obrazów kontenerów.

## Licencje

Tekst zasad udostępniam na licencji [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/deed.pl), a kod aplikacji na [PolyForm Noncommercial 1.0.0](https://polyformproject.org/licenses/noncommercial/1.0.0).

Możesz swobodnie grać i niekomercyjnie modyfikować zasady i aplikację zgodnie z ich warunkami. Jeżeli tworzysz coś nowego, chętnie się o tym dowiem, ale nie jest to obowiązkowe. Jeżeli masz pomysł na zmiany, również daj znać!

Dziękuję również [One Page Rules](https://www.onepagerules.com/) za inspirację i dowód tego, że dobry system bitewny może być prosty.

CC BY-NC-SA obejmuje autorskie teksty zasad SZOP, ich tłumaczenia, opisy zdolności i teksty kart. Przy udostępnianiu podaj źródło `SZOP (rozgladacz)`, dołącz odsyłacz do licencji i oznacz zmiany. Udostępniane opracowania obejmij tą samą licencją lub licencją zgodną z jej warunkami.

Przy przekazywaniu kopii autorskiego kodu SZOP zachowaj [tekst licencji](LICENSE) lub jej URL oraz wymagany wpis z [NOTICE](NOTICE). Materiały i biblioteki osób trzecich zachowują własne licencje. W sprawie komercyjnego wykorzystania materiałów lub kodu wymagającego osobnej zgody skorzystaj z formularza kontaktowego na stronie SZOP.

---

## Uruchomienie produkcyjne (Docker + brama)

Szczegółowa instrukcja krok po kroku: **[DEPLOY.md](DEPLOY.md)**

Skrócona wersja:

```bash
mkdir -p /srv/szop && cd /srv/szop
curl -fsSL https://raw.githubusercontent.com/rozgladacz/szop/main/docker-compose.yml -o docker-compose.yml
docker network inspect brama-szop >/dev/null
docker compose pull szop-app szop-backup
docker compose up -d --wait szop-app szop-backup
```

Publiczny HTTPS zapewnia osobny stos `brama`. Pełny lokalny smoke SZOP i OPOS uruchamia `scripts/dev-up.ps1` w siostrzanym repo `brama`; kontener developerski SZOP używa `.dev-data`.

---

## Konfiguracja

Aplikacja korzysta z pliku `.env` (opcjonalny) ładowanego przez `python-dotenv`. Wszystkie zmienne mają rozsądne wartości domyślne — aplikacja działa bez żadnej konfiguracji.

**Sekrety są auto-generowane** przy pierwszym starcie i zapisywane do `data/`:
- `data/.secret_key` — klucz podpisywania sesji
- `data/.webhook_token` — token webhooka aktualizacji

Pełna lista zmiennych z opisami: [`.env.example`](.env.example)

Kluczowe zmienne:

| Zmienna | Domyślna | Opis |
|---|---|---|
| `SECRET_KEY` | auto-gen | Klucz sesji |
| `DB_URL` | `sqlite:///./data/szop.db` | URL bazy danych |
| `DEBUG` | `false` | Tryb debugowania |
| `SESSION_HTTPS_ONLY` | `false` | Ustaw `true` za produkcyjną bramą HTTPS |
| `BACKUP_RETENTION_DAYS` | `14` | Retencja automatycznych backupów |
| `TRUSTED_HOSTS` | `*` | Dozwolone hosty (Host header guard) |

---

## Backup i przywracanie bazy

**Automatyczny backup:** kontener `szop-backup` (docker-compose) robi codzienną kopię o 03:00 do `data/backups/`. Retencja 14 dni (konfigurowalnie przez `BACKUP_RETENTION_DAYS`).

**W instalacji prywatnej przez panel admina** (`/admin`):
- **Pobierz bazę danych** — tworzy spójną kopię przez `VACUUM INTO` i pobiera jako plik `.db`
- **Wczytaj bazę danych** — upload pliku `.db`, atomowa podmiana z walidacją struktury

Szczegóły i procedura przywracania: [DEPLOY.md — Kopia zapasowa](DEPLOY.md#automatyczny-backup)

---

## Aktualizacja aplikacji (produkcja)

Na serwerze publicznym administrator otwiera **Aktualizacja** (`/admin/release`) i zatwierdza najnowsze stabilne wydanie GitHub. Po weryfikacji obrazu usługa hosta robi spójną kopię bazy, aktualizuje oba kontenery SZOP i sprawdza wynik. W czasie instalacji występuje przerwa.

[Pierwsze wdrożenie i konfiguracja usługi](DEPLOY.md#aktualizacja) wymagają dostępu do hosta. Na instalacji bez tej usługi panel pokazuje informację o braku konfiguracji.

Procedura wydawania nowych wersji (dla maintainera): [RELEASE.md](RELEASE.md)

---

## Narzędzia developerskie

- Testy: `pytest -q` (lub `make test`)
- Serwer deweloperski: `uvicorn app.main:app --reload --port 8001` (lub `make dev`)

### Szybki setup testów (Windows PowerShell)

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\setup-tests.ps1
```

Opcje:
- Pełna suite testów: `.\scripts\setup-tests.ps1 -RunAll`
- Dedykowany runner testów node: `.\scripts\run-node-parity-tests.ps1`
