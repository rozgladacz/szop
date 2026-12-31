# Wdrożenie SZOP

SZOP jest niezależnym stosem aplikacyjnym. Publiczne porty, certyfikaty i routing należą do osobnego repozytorium `brama`.

## Wymagania

- Docker Engine 24+ i Docker Compose 2.24.4+,
- działająca zewnętrzna sieć `brama-szop`,
- dostęp do obrazu `ghcr.io/rozgladacz/szop`,
- trwały katalog `/srv/szop/data` z produkcyjną bazą SZOP.

## Preflight i backup

Przed zmianą obrazu lub konfiguracji:

```bash
cd /srv/szop
docker compose ps
docker compose config --quiet
umask 077
cp docker-compose.yml docker-compose.pre-change.yml
test ! -f .env || cp .env .env.pre-change
```

Utwórz spójną kopię na hoście według sekcji o aktualizacji. W instalacji prywatnej możesz ją także pobrać z panelu administratora. Nie kopiuj działającego pliku SQLite zwykłym `cp` bez zatrzymania aplikacji.

## Instalacja lub uzgodnienie stosu

```bash
mkdir -p /srv/szop
cd /srv/szop
umask 077
test -f .env || cp .env.example .env
chmod 600 .env
# Ustaw SZOP_IMAGE na konkretny tag i skonfiguruj dostęp według sekcji poniżej.
docker network inspect brama-szop >/dev/null
docker compose config --quiet
docker compose pull szop-app szop-backup
docker compose up -d --wait szop-app szop-backup
```

Kontenery korzystają z `/srv/szop/data`. Nie twórz pustej bazy w miejsce istniejącej produkcyjnej `data/szop.db`.

## Publiczne testy

Produkcyjny `docker-compose.yml` uruchamia fabrykę `app.main:public_app`. Kontener aplikacji odmawia startu bez `PUBLIC_ORIGIN` w postaci adresu HTTPS albo przy próbie użycia `LOCAL_PUBLIC_PREVIEW`. Użyj obrazu zawierającego tę fabrykę. `docker-compose.dev.yml` uruchamia aplikację deweloperską z wyłączonym trybem publicznym.

Przygotuj bazę SQLite dla publicznej instancji przed uruchomieniem kontenera. Jeśli pliku brakuje, tryb publiczny zatrzyma start, zanim aplikacja skopiuje bazę startową z repozytorium.

Kontener `szop-app` działa za Caddy z repo `brama` w izolowanej sieci `brama-szop`. W `.env` wpisz domenę widoczną w przeglądarce i stały adres Caddy w tej sieci. Healthcheck łączy się przez loopback i używa nazwy hosta z `PUBLIC_ORIGIN`.

```dotenv
PUBLIC_ORIGIN=https://twoj-szop.duckdns.org
TRUSTED_HOSTS=twoj-szop.duckdns.org
SESSION_HTTPS_ONLY=true
FORWARDED_ALLOW_IPS=172.30.30.10
REGISTRATION_OPEN=false
```

Adres `172.30.30.10` jest przykładem. W repo `brama` przypisz adres Caddy w `services.caddy.networks.szop-edge.ipv4_address`. Sieć używana ze stałym adresem wymaga jawnej podsieci. Sprawdź członków sieci i adres Caddy przez `docker network inspect brama-szop`. Uvicorn 0.29.0 przyjmuje listę dokładnych adresów IP. Ogranicz zaufanie do nagłówków proxy do Caddy i zweryfikuj, że port aplikacji pozostaje niedostępny bezpośrednio z internetu. [Obsługa nagłówków proxy w Uvicorn 0.29.0](https://github.com/Kludex/uvicorn/blob/0.29.0/uvicorn/middleware/proxy_headers.py) · [Konfiguracja podsieci Docker](https://docs.docker.com/reference/cli/docker/network/create/#specify-advanced-options)

Przed startem zweryfikuj konta w bazie przeznaczonej do publikacji. Jeśli administrator wymaga inicjalizacji lub rotacji hasła fabrycznego, ustaw na pierwszy start `INITIAL_ADMIN_PASSWORD` na losowe hasło o długości co najmniej 15 znaków. Zapisz je w menedżerze haseł i usuń zmienną po udanym starcie i sprawdzeniu logowania. Publiczny tryb odrzuca start z hasłem fabrycznym i wymaga ciasteczek Secure oraz skonfigurowanych hostów. Starsze wydania bazy startowej zawierały konta. Zmień odziedziczone hasła. Przy rotacji po potencjalnym użyciu starego hasła wygeneruj też nowy `SECRET_KEY`, aby unieważnić stare ciasteczka sesji.

W publicznym bloku SZOP w Caddyfile ustaw ograniczenie ciała żądań. Poniższy fragment dopisz przed `reverse_proxy` i sprawdź przez `caddy validate` w repo `brama`. [Dokumentacja limitu ciała żądania w Caddy](https://caddyserver.com/docs/caddyfile/directives/request_body)

```caddyfile
@auth path /auth/*
@other not path /auth/*
request_body @auth {
    max_size 4096
}
request_body @other {
    max_size 1MB
}
```

Zostaw jeden kontener aplikacji z jednym workerem. Jeden proces współdzieli liczniki prób logowania i rejestracji w RAM. Uvicorn przyjmuje domyślnie do 64 równoległych połączeń lub zadań i odrzuca nadmiar statusem `503`. Wartość można ustawić przez `UVICORN_LIMIT_CONCURRENCY` w `.env`.

Po weryfikacji HTTPS, logowania administratora, kopii zapasowej i konfiguracji Caddy ustaw `REGISTRATION_OPEN=true` albo usuń tę zmienną i włącz rejestrację w panelu administratora. Jawna wartość w `.env` ma pierwszeństwo przed panelem. Formularz wymaga pseudonimu i hasła oraz zawiera pole pułapkę dla prostych botów. Na pierwszą turę testów ustaw losowy `PUBLIC_REGISTRATION_CODE` i udostępniaj go zainteresowanym osobno. Sam podpis formularza i pole pułapka ograniczają proste automaty. Rejestracja tworzy do jednego konta na 60 sekund i zatrzymuje się przy 100 kontach. Usuwanie użytkowników przez publiczny panel jest wyłączone, aby prywatne dane nie stały się wspólne. Adresy IP służą aplikacji do krótkotrwałego ograniczania prób w pamięci, baza ich nie zapisuje. Log dostępu Uvicorn jest wyłączony w obrazie. Caddy ma niezależny log dostępu, który może zawierać IP i parametry URL. Jeśli potrzebujesz logu, skonfiguruj odfiltrowanie tych pól, krótki okres przechowywania i ograniczony dostęp do plików. [Filtrowanie logów Caddy](https://caddyserver.com/docs/caddyfile/directives/log)

Zależności wydania są przypięte w `requirements.txt`. Przed wdrożeniem sprawdź logowanie, rejestrację, limit prób i zakres danych w logach Caddy. [Komunikaty bezpieczeństwa FastAPI](https://github.com/fastapi/fastapi/security/advisories) · [Komunikaty bezpieczeństwa Starlette](https://github.com/Kludex/starlette/security/advisories) · [Komunikaty bezpieczeństwa python-multipart](https://github.com/Kludex/python-multipart/security/advisories)

W trybie publicznym hasło gracza ma od 8 do 128 znaków. Dla administratorów minimum wynosi 15 znaków.

Panel pokazuje blokadę przełącznika, gdy `REGISTRATION_OPEN` jest ustawiona w środowisku. Aby zmieniać stan rejestracji z panelu, usuń zmienną i odtwórz kontener.

Wycena i zapis oddziału obsługują do 100 modeli oraz 1000 instancji wyposażenia i zdolności łącznie. Liczniki typu „na model” mnożą się przez liczebność oddziału. Definicja oddziału może udostępniać do 100 opcji wyposażenia i zdolności. Przekroczenie limitu zwraca HTTP 422 przed kosztowną alokacją.

### Otwarte ustalenia audytu

- Nowy plik `seeds/szop.db.seed` zawiera wyłącznie publiczny katalog i przykładowe patrole. Do nowego pokazu przygotuj osobną kopię tego pliku pod docelową nazwą bazy oraz ustaw `INITIAL_ADMIN_PASSWORD`. Tryb publiczny wymaga wcześniej przygotowanego pliku. Aktualizacja obrazu nie zastępuje istniejącej bazy ani nie usuwa dawnych kont.
- Zweryfikuj na serwerze połączenie przez Caddy, zaufane IP proxy, limity ciała żądań i zakres zapisywanych logów.

## Skrzynka kontaktowa i powiadomienia

Gość lub zalogowany gracz może skorzystać z **Kontakt**. Przy zamkniętej rejestracji link jest również pod logowaniem. Administratorzy tej instalacji czytają i usuwają wpisy w **Użytkownicy → Wiadomości**. Odpowiadają poza SZOP. Adres lub nick podany przez nadawcę jest opcjonalny i nie potwierdza jego tożsamości. Nie przekazuj na tej podstawie haseł ani dostępu do istniejącego konta.

Formularz przyjmuje do 320 znaków treści i 80 znaków danych do odpowiedzi. Ma podpis związany z sesją, okno 2 s – 15 min i ukryte pole dla botów. W jednym procesie obowiązuje limit 5 prób z sieci i 30 łącznie w oknie minutowym oraz 2 poprawnych zgłoszeń z sieci i 10 łącznie w oknie godzinnym. Restart zeruje te liczniki. Pojemność skrzynki wynosi 100 wpisów. Zadbaj o poprawny adres zaufanego proxy opisany wyżej.

Plik `data/contact.sqlite3` jest oddzielny od bazy gry i jej automatycznych kopii. Chronić należy cały katalog `data`. Wiadomości są przechowywane jako zwykły tekst. Po 30 dniach usuwa je najbliższa kontrola skrzynki, otwarcie panelu wiadomości lub nowy zapis. Po odtworzeniu samej bazy gry treść skrzynki pozostaje bez zmian. Kopie całego wolumenu mogą przechowywać wiadomości dłużej.

Powiadomienia są opcjonalne. W produkcyjnym `.env` z prawidłowym `PUBLIC_ORIGIN` ustaw wartości zgodnie z przykładem. Użyj dedykowanego konta SMTP lub hasła aplikacji. Nie zapisuj sekretów w repozytorium.

```dotenv
CONTACT_NOTIFY_TO=administrator@example.org
CONTACT_SMTP_HOST=smtp.example.org
CONTACT_SMTP_PORT=465
CONTACT_SMTP_USER=szop@example.org
CONTACT_SMTP_PASSWORD=<hasło aplikacji>
```

Port 465 używa TLS od początku połączenia, port 587 wymaga STARTTLS. Jeśli login SMTP nie jest adresem nadawcy, dodaj `CONTACT_SMTP_FROM`. Po zmianie ustawień odtwórz proces przez `docker compose up -d --force-recreate --no-deps szop-backup`. Bez Compose rolę harmonogramu pełni `python -m app.scripts.backup_loop` uruchomiony z tą samą konfiguracją i katalogiem danych. Sam serwer WWW nie wysyła poczty. Puste `CONTACT_NOTIFY_TO` wyłącza powiadomienia. Instalacja lokalna i tryb podglądu nie wysyłają poczty.

Harmonogram sprawdza skrzynkę po starcie i co 15 minut. Wysyła liczbę nowych, nadal dostępnych wiadomości i link do panelu. Pomija treść i dane do odpowiedzi. Wpisy odebrane w trakcie wysyłki trafiają do następnego powiadomienia. Limit jednej próby na 24 godziny działa także po restarcie i po błędzie SMTP. Przy błędzie wpisy pozostają w kolejce. Szczegóły konfiguracji sprawdź w `.env`, a typ błędu w `docker compose logs szop-backup`.

## Dostęp lokalny

Do lokalnego uruchomienia kontenerowego użyj `scripts/dev-up.ps1` z repo `brama`. Bez bramy:

```powershell
docker network inspect brama-szop *> $null
if ($LASTEXITCODE -ne 0) { docker network create brama-szop }
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build szop-app
```

SZOP będzie dostępny na `http://127.0.0.1:8001`, z osobnymi danymi w `.dev-data`.

Do lokalnego sprawdzenia chronionej rejestracji uruchom osobny proces Uvicorna z `--host 127.0.0.1 --port 8002 --no-proxy-headers` na kopii rzeczywistej bazy. Ustaw dla niego `LOCAL_PUBLIC_PREVIEW=true`, `PUBLIC_ORIGIN=http://127.0.0.1:8002`, `TRUSTED_HOSTS=127.0.0.1`, `SESSION_HTTPS_ONLY=false`, `DEBUG=false` oraz `REGISTRATION_OPEN=true`. Skieruj `DATA_DIR` i `DB_URL` na katalog i plik kopii, a jeśli kopia zawiera fabryczne hasło administratora, ustaw losowe `INITIAL_ADMIN_PASSWORD` zgodnie z sekcją o testach publicznych. Formularz będzie dostępny na `http://127.0.0.1:8002/auth/register`. Tryb podglądu wymaga połączeń po loopback i jest przeznaczony do lokalnego procesu bez reverse proxy.

## Aktualizacja

### Pierwsza instalacja panelu na serwerze

Pierwsze przejście z 1.4.0 wykonaj z hosta po zatwierdzeniu wdrożenia. Aplikacja przy starcie migruje Transport do aur, dzieli starsze oddziały na modele i przelicza ceny. Najpierw przećwicz zmianę na spójnej kopii, sprawdź liczbę rozpisek i oddziałów, przydziały sprzętu, powiązania bohaterów, karty oraz zgodność kosztów z eksportem. Wyjaśnij każdy pominięty oddział i ostrzeżenia o limitach. Upewnij się, że na dysku jest miejsce na obrazy i kilka kopii bazy.

Panel wymaga Linuksa z systemd, Pythona 3.10+ z SQLite, dostępu przez HTTPS do GitHub Releases i GHCR, standardowego Compose i bazy `/srv/szop/data/szop.db` na tym samym systemie plików co `/srv/szop`. Zostaw domyślne `DATA_DIR` i `DB_URL`. Nie ustawiaj `APP_VERSION` w pliku `.env`. Weryfikuj wartość z obrazu. Usługa hosta korzysta z uprawnień roota do Dockera. Tylko zaufany administrator hosta może zmieniać jej kod, pliki Compose, katalog projektu i `.env`. Katalog `data` pozostaje zapisywalny dla UID 1000.

1. Skopiuj z zatwierdzonego wydania plik `docker-compose.updater.yml` i oba pliki usługi z `scripts/`. Zachowaj konfigurację dotychczasowego stosu. Porównaj główny plik Compose z wydaniem. Ustal digest manifestu wydania, sprawdź repozytorium i wersję obrazu oraz dostępność poprzedniego obrazu do odtworzenia. Polecenia wykonuj jako root w jednej sesji Bash.
2. Zainstaluj usługę i przygotuj **oddzielną** konfigurację docelową.

```bash
set -eu
cd /srv/szop
umask 077
install -D -m 0755 scripts/szop_updater.py /usr/local/lib/szop/szop_updater.py
install -m 0644 scripts/szop-updater.service /etc/systemd/system/szop-updater.service
systemctl daemon-reload
systemctl enable --now szop-updater.service
systemctl is-active szop-updater.service
test -S /var/lib/szop-updater/control.sock
backup=$(mktemp -d /srv/szop/.deploy-XXXXXXXX)
install -m 0600 .env "$backup/before.env"
install -m 0600 .env "$backup/next.env"
cp docker-compose.yml "$backup/before.yml"
docker compose ps > "$backup/services.txt"
printf '%s\n' "$backup"
```

3. W `$backup/next.env` ustaw jeden wiersz `SZOP_IMAGE=ghcr.io/rozgladacz/szop@sha256:<64 cyfry szesnastkowe>` bez cudzysłowów. Sprawdź, czy powłoka nie nadpisuje tej zmiennej. Pobierz obraz przed przerwą. Po włączeniu panelu **zawsze używaj obu plików Compose**, w tym podczas zmian konfiguracji i ręcznego restartu.

```bash
unset SZOP_IMAGE
szop_compose() { docker compose -f docker-compose.yml -f docker-compose.updater.yml "$@"; }
szop_compose --env-file "$backup/next.env" config --quiet
szop_compose --env-file "$backup/next.env" pull szop-app szop-backup
docker compose stop szop-app szop-backup
python3 - "$backup/before.db" <<'PY'
import sqlite3, sys
from contextlib import closing
with closing(sqlite3.connect("file:data/szop.db?mode=ro", uri=True)) as src:
    with closing(sqlite3.connect(sys.argv[1])) as dst:
        src.backup(dst)
        if dst.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise SystemExit("Błąd kopii SQLite")
        print("Naruszenia FK przed migracją", len(dst.execute("PRAGMA foreign_key_check").fetchall()))
PY
sha256sum "$backup/before.db" > "$backup/before.sha256"
touch /var/lib/szop-updater/maintenance
install -m 0600 "$backup/next.env" .env
szop_compose up -d --wait --wait-timeout 150 szop-app szop-backup
szop_compose ps
```

4. Przed otwarciem zapisów sprawdź logi migracji i oba obrazy. Na spójnej kopii po zmianie zweryfikuj `PRAGMA quick_check`, brak nowych naruszeń `foreign_key_check`, znacznik `quote-v4` w `cost_migrations`, kompletność podziałów i zgodność rozpisek z eksportem. Jeśli kopia sprzed migracji nie powstała, przerwij operację i uruchom poprzednie usługi z nienaruszoną bazą i dotychczasową konfiguracją. W razie błędu po migracji użyj procedury odtwarzania poniżej.
5. Po pozytywnej weryfikacji usuń **wyłącznie** znacznik `/var/lib/szop-updater/maintenance`. Sprawdź HTTPS, logowanie i panel `/admin/release` na koncie administratora, odmowę dla gracza oraz brak propozycji instalacji tej samej wersji. Po restarcie usługi poza czasem aktualizacji sprawdź ponownie połączenie z panelu. Pozostaw pozostałe stosy serwera bez zmian.

### Kolejne wydania z panelu

Administrator otwiera **Aktualizacja**, sprawdza numer i potwierdza krótką przerwę. Panel proponuje tylko nowsze stabilne wydanie GitHub `rozgladacz/szop` z tagiem `vX.Y.Z`. Proces hosta ponownie sprawdza tag i digest manifestu GHCR, pobiera obraz i blokuje drugie zlecenie. Zatrzymuje obie usługi, zapisuje `before.env` i spójną kopię `before.db` w prywatnym katalogu `.deploy-*`, aktualizuje przypięcie obrazu i uruchamia obie usługi. Kontroluje ich zdrowie, wersje, identyfikatory obrazów, integralność bazy, znacznik migracji v4, skład rozpisek i nowe naruszenia kluczy obcych. Po błędzie próbuje przywrócić poprzedni obraz z jego bazą. Katalogi wdrożeń zawierają sekrety i dane użytkowników. Przechowuj je z uprawnieniami tylko dla roota i ustal retencję niezależnie od codziennych kopii.

Aplikacja ma dostęp do gniazda Unix `control.sock` (root, GID 1000, tryb 0660) w katalogu montowanym tylko do odczytu. Nie montuj `docker.sock`. Ogranicz dostęp lokalnych użytkowników do grupy 1000. Pełne kopie, przywracanie danych i zmiany samej usługi aktualizacji pozostają po stronie hosta. Przy zmianie skryptu lub jednostki systemd ponów instalację plików, `daemon-reload` i restart usługi po zakończeniu bieżącego zadania. Instalacja bez usługi hosta pokazuje w panelu informację o braku konfiguracji.

### Odzyskiwanie po przerwaniu aktualizacji

Sprawdź `systemctl status szop-updater`, `journalctl -u szop-updater`, `/var/lib/szop-updater/status.json` i stan obu usług Compose. Etap `interrupted` wstrzymuje nowe zlecenia do wyjaśnienia. Przed ręczną naprawą upewnij się, że nie trwa instalacja, zatrzymaj usługę aktualizującą i obie usługi SZOP. Zweryfikuj, z którego wdrożenia pochodzą kopia i poprzednie przypięcie. Jeśli aplikacja przyjęła już nowe zapisy, najpierw zabezpiecz je i uzgodnij sposób odzyskania. Przywracanie całej bazy cofnie te zapisy.

Użyj poniższej procedury ręcznej z `before.env` i `before.db` z tego samego katalogu. Po nieudanej pierwszej instalacji odtwórz też poprzedni plik Compose bez rozszerzenia. Po weryfikacji obu usług i danych przenieś ewentualny `status.json` ze stanem `interrupted` do prywatnego katalogu wdrożenia, usuń znacznik `maintenance` i uruchom `systemctl start szop-updater`. Sprawdź panel i logowanie. Kod stanu `restored` oznacza udany automatyczny powrót.

## Automatyczny backup

`szop-backup` wykonuje codzienną kopię do `data/backups/`. Retencję i godzinę kontrolują `BACKUP_RETENTION_DAYS` oraz `BACKUP_HOUR`.

Kopię poza serwer można zsynchronizować po SSH. W trybie prywatnym można ją też pobrać przez panel administratora.

```bash
rsync -az root@serwer:/srv/szop/data/backups/ ./local-backups/
```

## Ręczne przywracanie

Przed przywróceniem sprawdź integralność kopii. Ustaw `backup` na pełną ścieżkę do zweryfikowanego katalogu wdrożenia. Poniższe polecenia dotyczą instalacji z panelem i standardową ścieżką bazy. Upewnij się, że obie usługi są zatrzymane i nikt nie zapisuje do bazy.

```bash
set -eu
cd /srv/szop
umask 077
: "${backup:?Wybierz katalog wdrożenia}"
test -f "$backup/before.db"
test -f "$backup/before.env"
szop_compose() { docker compose -f docker-compose.yml -f docker-compose.updater.yml "$@"; }
szop_compose stop szop-app szop-backup
failed=$(mktemp -d /srv/szop/.recovery-XXXXXXXX)
for path in data/szop.db data/szop.db-wal data/szop.db-shm data/szop.db-journal; do
    if test -e "$path"; then mv -- "$path" "$failed/"; fi
done
install -m 0600 -o 1000 -g 1000 "$backup/before.db" data/szop.db
install -m 0600 "$backup/before.env" .env
unset SZOP_IMAGE
szop_compose up -d --wait --wait-timeout 150 szop-app szop-backup
```

Nie uruchamiaj starszego obrazu z nowszym schematem bez potwierdzonej zgodności migracji.

## Diagnostyka

```bash
cd /srv/szop
docker compose ps
docker compose logs --tail 100 szop-app
docker compose logs --tail 100 szop-backup
journalctl -u szop-updater -n 20
docker network inspect brama-szop
```

Sekrety `.secret_key`, `.webhook_token`, plik `.env`, jego kopie oraz baza wymagają ograniczonego dostępu.
