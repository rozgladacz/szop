# HANDOFF — kontakt-offline

> **Wątek:** Udostępnić repozytorium i kontakt z administratorem także bez rejestracji.
> **Status:** Ready for archive
> **Utworzony:** 2026-12-17
> **Ostatnia aktualizacja:** 2026-12-17

## Cel
Ułatwić lokalną instalację SZOP z publicznego repozytorium. Umożliwić gościom kontakt bez publikacji adresu administratora, z ochroną przed spamem.

## Pliki dotknięte, blokady zwolnione
- `app/templates/{base,downloads,auth_login,auth_register,users_list,contact,inbox}.html`, `app/locales/{pl,en}.json`, `README.md`, `DEPLOY.md`, `.env.example`, `.gitattributes` i pliki Bootstrapa.
- `app/routers/{auth,users}.py`, `app/services/{public_access,contact,contact_mail}.py`, `app/middleware_public.py`, `app/db.py`, `app/scripts/backup_loop.py`, `tests/test_{i18n,public_access,backup_scheduler,strategic_cards}.py`.

## Blokuje / Blokowane przez
Sprawdzono publiczne-testy i wersja-angielska. Prace wdrożone. Bez zmiany dotychczasowych ustawień rejestracji, silnika kosztów i zasobów rozmiar-podstawki.

## Gałąź git
- **Branch:** `Rozwoj`
- **Base:** `main`

## Plan implementacji
- [x] Wybrano pliki i fragmenty tego wątku do commita na Rozwoj. Na kopii z indeksu pełny pytest dał 487 zdanych. Baza startowa ma zero kont, poprawną integralność i zero wadliwych kluczy obcych. Podręczniki i zmiany pozostałych wątków pozostawiono poza indeksem. Workflow wydania uruchamia się tylko dla tagów wersji.
- [x] Podlinkowano oficjalną stronę One Page Rules w README i w widoku pobierania PL/EN. Warstwy to dokumentacja, szablon, tłumaczenia i test renderowania. Dane, backend, JS oraz CSS bez zmian. Zweryfikowano oba języki w teście, git diff --check i pełny pytest, 495 zdanych. LICENSE i NOTICE są lokalnie, poza indeksem Git.
- [x] Wzmocniono blokadę polskich podręczników SZOP DOCX i PDF w sekcji krytycznej AGENTS.md. Wprowadzono dopisek użytkownika w README i na stronie pobierania wraz z wersją EN. Layer Checklist obejmuje instrukcję, dokumentację, szablon i tłumaczenia. Model, backend, JS i CSS bez zmian. Przegląd istniejącego widoku i tłumaczeń, HTTP 200 w obu językach z poprawnymi odsyłaczami, zgodne sumy kontrolne podręczników i pełny pytest z wynikiem 495 zdanych.
- [x] Licencje i dopisek PL/EN na stronie pobierania. Zakres w README i NOTICE, pełny tekst PolyForm w repo i deklaratywne dołączenie tych plików do obrazu Docker. 83 testy widoków i dostępu zdane. Podręczniki i pliki zasad wyłącznie do odczytu. Dopisek do podręcznika przekazać w odpowiedzi.
- [x] Porównano Małe starcia z Firefight i Age of Fantasy: Skirmish, odnotowano inspiracje kart i sytuację wzorów oraz tabel. Skorygowano odniesienia do obecnych i archiwalnych plików zasad w docs/pochodzenie-zasad.md.
- [x] Zweryfikowano dopisek PL/EN, zgodność treści LICENSE z tekstem wydawcy, obecność LICENSE i NOTICE w deklaracji COPY dla Dockerfile, odsyłacze oraz 11 sum kontrolnych plików zasad. Ręczny przegląd zmian i wywołań widoku pobierania, pełny pytest -q dał 495 zdanych. Zakaz edycji podręczników wynika wprost z polecenia użytkownika. Nie zmieniano podręczników i nie wdrażano.

### Layer Checklist dla licencji
- Dane, API, JS i własny CSS bez zmian. Strona pobierania korzysta z istniejącego szablonu, tłumaczeń PL/EN i formularza kontaktu. Dockerfile kopiuje dokumenty licencyjne, bez zmiany uruchomienia. Pytest obejmuje stronę pobierania i odsyłacze w obu językach, ręczny przegląd sprawdza klasyfikację dokumentów i zakres zmiany.
- [x] Rozszerzono raport o oś czasu od Grimdark Future 3.3 i Moje OPR do Grimdark Future 3.6.1 i polskiego projektu v2. Porównano teren, Podwójny, Kontrę, aktywacje, morale, rozstawienie, czary, karty i wycenę. Zweryfikowano polski PDF OPR ze stopką 3.5.0, historyczne PDF-y SZOP, daty commitów, aktualny DOCX i odsyłacze do plików. Po przeglądzie dokumentacji i diffie pełny pytest -q, 495 zdanych. Zakres zmian ograniczony do raportu i handoffu.
- [x] Po uwagach autora odróżniono polską v2 od v1 i v2 EN, zweryfikowano chronologię Szturmowej i wycofanie Waagh. Korekta w docs/pochodzenie-zasad.md. Model, backend, JS, CSS i testy kodu bez zmian. Sprawdzono tabele i akapity DOCX, historię Git, źródła OPR, spójność raportu i linków. Szturmowa w 27c45c7 z 23.09.2025 poprzedza wydanie OPR 3.6 z 29.10.2026. W polskim SZOP_v2.docx (SHA-256 od 0f457cd921) nie ma już wierszy Waagh. Starszy tekst pozostał w angielskim DOCX i PDF-ach. Przegląd dokumentacji i pełny pytest -q, 495 zdanych.
- [x] Nowa baza z jawnego katalogu, 5 publicznych patroli po 3 oddziały, 0 kont. 30 testów katalogu i kart. Wycofana zdolność ma nową etykietę z zachowaniem klucza. 4 osierocone wykluczenia broni i błędne klucze obce starej bazy nie przeszły do nowego pliku.
- [x] Porównanie z Core Rules 3.6.1, Mission Cards 3.6.0, materiałami GW i historyczną wersją Moje OPR. Raport w docs/pochodzenie-zasad.md. W instrukcjach pozostały nazwy na stronie 5.
- [x] Uzupełnić przykłady do limitu 1000 punktów, 4–8 oddziałów i jednego bohatera zgodnie z SZOP s. 1. Przypisać Wodzowi plemienia z grupy Bohaterowie brakującą flagę w katalogu demonstracyjnym. Nie zmieniać kalkulacji punktów. 31 testów z nowym składem patroli.
- [x] Testy całego repo, kontrola miejsc użycia, uruchomienia i ponownego startu, simplify, review, security-review i diff.
- [x] Po przeglądzie usunąć z katalogu demonstracyjnego trzy nieobsługiwane etykiety „Bez osłon” (wycofane w df243e8), zaktualizować Latający → Skok (199858b) i Unik → Przewidywalny. Uprościć kontrolę odtworzenia katalogu. Zostawić mechanikę i zgodność starszych instalacji.

### Weryfikacja nowej bazy
- W .venv jest stary Starlette 0.37.2, który nie przyjmuje argumentu client w teście lokalnego podglądu. Użyto obecnego w projekcie zestawu .dev-data/public-upgrade z wersją 1.9.0 zgodną z requirements.txt. Po poprawkach 32 testy bazy i kart oraz pełny pytest -q, 495 zdanych. Ruff czysty dla nowych plików. git diff --check bez błędów.
- TestClient na świeżym katalogu, zalogowanie, 24 widoki w tym 5 armii, 7 zbrojowni i 5 patroli, dwa widoki czarów, restart z zachowaną zmianą użytkownika. Przy starcie powstaje jedno konto admin. Katalog ma 0 kont. Kontrola pliku i kluczy obcych poprawna, brak dawnych skrótów haseł i loginu dodatkowego konta. Powtórne wygenerowanie dało identyczne bajty.
- Przeglądy ręczne. build_starter wywołują tylko CLI i testy, prywatne rekordy nie są źródłem danych. Wycena, rozmiary, opisy czarów i kolejność przez istniejące funkcje. Sync definicji używa stałego klucza dawnej zdolności. init_db wywołuje app/main.py i testy. Istniejącej bazy nie zastępuje. Awaryjne tworzenie armii rozpoznaje także dawną nazwę karabinu. Bez zmian JS i obliczeń na gorącej ścieżce.
- Zmiany lokalne. Bez podmiany data/szop.db, przepisywania historii Git ani publikacji. Pozostawiono pliki Word i PDF do decyzji właściciela.

### Layer Checklist dla czystej instalacji
- Dane i backend: `scripts/starter_catalog.json`, `scripts/build_starter.py`, `seeds/szop.db.seed`, awaryjne nazwy w `app/db.py`. Bez ingerencji w bazę działania, historię Git, logowanie i aktualizacje schematu. Nowe rozpiski demonstracyjne z istniejącej ścieżki dodawania jednostki. Bez dodatkowych zapytań /quote lub /rosters.
- Interfejs: przykład w `app/templates/collection_unit_detail.html`, neutralna nazwa wycofanej zdolności w `app/data/abilities.py`, `app/locales/abilities.en.json`, `docs/translation-glossary.md`, `app/static/docs/SZOP_Zdolnosci.md`. Zachować identyfikator dla istniejących danych. JS, payload i CSS bez zmian.
- Testy: `tests/test_starter.py`, istniejący test kart i startu. Instrukcje `README.md`, `DEPLOY.md`, `docs/README.md` oraz raport `docs/pochodzenie-zasad.md`. Bez zmian podręczników binarnych i licencji.

### Wcześniejsze etapy
- [x] Repozytorium, lokalne zasoby, instrukcja instalacji i testy /downloads.
- [x] Poprawić brak migracji w `app/db.py`, przetestować start i ponowne otwarcie rozpisek w `tests/test_strategic_cards.py` i zweryfikować offline.
- [x] Kontakt i ochrona przed spamem, widok administracyjny, tłumaczenia i testy.
- [x] Powiadomienia SMTP, trwały limit wysyłki, harmonogram, dokumentacja i testy.

### Layer Checklist
- Model: brakująca migracja istniejącego pola rosters.strategic_cards_json TEXT NULL. Wiadomości i stan wysyłki w osobnym DATA_DIR/contact.sqlite3 poza eksportami bazy graczy. Bez zmian kont, bazy źródłowej i seeda.
- Backend: SSR, get_registration_open, kontrola dostępu do skrzynki i ochrona formularza. Brak zmian API wyceny i dodatkowych zapytań w /quote i /rosters.
- JS/CSS: lokalne pliki tej samej wersji Bootstrap, bez zmian własnego JS i CSS. Szablony i katalogi PL/EN.
- Testy: PDF i brak PDF, link, rejestracja otwarta/zamknięta, gość, gracz, admin, limity, walidacja, escaping.
- Harmonogram: `app/scripts/backup_loop.py`, `app/services/contact.py`, `app/services/contact_mail.py`, `.env.example`, `DEPLOY.md`, testy w `test_backup_scheduler.py`. Raz na 24 h, tylko nowe, bez treści i adresu gracza, bez poczty w trybie offline.

### Weryfikacja end-to-end
- [x] Pełny pytest -q dla pierwszego etapu, 467 testów.
- [x] Call-site check dla migracji i widoków offline.
- [x] Smoke na kopii bazy. PL/EN i link sprawdzone w przeglądarce.
- [x] /simplify, /review, /security-review etapu offline. Bez nowych uwag Ruff. W publicznej historii są stare bazy, do decyzji właściciela.
- [x] Pełny pytest, call sites i smoke kontaktu.
- [x] /simplify, /review i /security-review kontaktu oraz maili.
- [!] Jednorazowy odbiornik na loopback odrzucony przez walidację certyfikatu testowego. Nie wyłączono weryfikacji TLS.
- [x] SMTP i STARTTLS w pamięci, TLS 1.3, z weryfikacją testowego łańcucha, adresata, nagłówków, treści i limitu.
- [x] Ponowny pytest i diff review. 491 zdanych w bieżącym drzewie z równoległym wątkiem koszt-aur. Bez zmian w cudzych plikach. git diff --check bez błędów, Ruff bez nowych naruszeń.

## Decyzje i odkrycia
- GitHub potwierdza publiczne rozgladacz/szop. Publiczny link musi być niezależny od konfiguracji aktualizatora.
- Zmiany zastane w HANDOFF.md, innych wątkach i edytorze rozpisek pozostają nienaruszone.
- 2026-12-17: Czekamy na wybór kanału kontaktu po porównaniu. Model i backend kontaktu są na razie propozycją. Bootstrap v5.3.3 z jsDelivr i licencja w app/static/vendor, oba hashe zgodne z SRI. 3 testy /downloads i lokalizacji zaliczone.
- 2026-12-17: Nowa instalacja na bazie z repo, po zalogowaniu błąd 500, jedyny brak w schemacie po migracji to strategic_cards_json. Dodanie przy starcie nie zmienia widoków, JS, CSS ani liczby zapytań w trakcie pracy.
- Nowa instalacja po poprawce z zablokowanymi zewnętrznymi połączeniami TCP przeszła logowanie i pobranie 10 widoków oraz 26 zasobów. Widoczne 7 rozpisek, drugi start zachowuje karty.
- _migrate_schema jest wywoływane przez init_db na starcie i testy migracji. Sprawdzanie kolumn tylko na starcie SQLite, bez zmian bieżących kart. Wszystkie 26 szablonów potomnych base.html korzysta z tych samych zasobów lokalnych. /downloads ma niezależny link także bez PDF. Podgląd na kopii rzeczywistej bazy (9 rozpisek, quick_check ok) potwierdził oba języki i brak błędów w konsoli.
- Użytkownik wybrał skrzynkę z powiadomieniem na wskazany adres najwyżej raz dziennie, jeśli od ostatniej wysyłki są nowe wiadomości. Wykorzystujemy harmonogram obok backupu i SMTP z TLS. Bez prawdziwej wysyłki w testach.
- /auth/contact, /users/messages, osobny token na potrzeby kasowania. 12 testów ukierunkowanych z katalogami i uprawnieniami. Limit 2 na sieć i 10 razem w godzinnym oknie, najwyżej 100 wpisów.
- Test SMTP z symulowanym klientem i rzeczywistym kontekstem TLS wymagał odczytu systemowego magazynu certyfikatów poza sandboxem. Powtórzenie 10/10. Izolujemy także magazyn systemowy dla testów jednostkowych. Wysłanie testowego maila na zewnątrz nie jest częścią zadania.
- Pełne 484/484. Przeglądarka 1280 i 360 px, linki PL/EN z logowania i rejestracji, otwarcie mobilnego menu, zapis fikcyjnej wiadomości na kopii lokalnej (1 wpis, quick_check ok), bez błędów konsoli. Podgląd zamknięty.
- Wywołania: GET i błędy logowania 400/429 używają ustawienia rejestracji, sukces logowania i rejestracji prowadzi na / z wyjątkiem administratora wchodzącego z linku skrzynki. Zachowano limity i weryfikację kodu rejestracji. Kontakt używa oddzielnego nonce i liczników. Odczyt i usuwanie tylko w users, wysyłka tylko przez backup_loop z rezerwacją próby przed rozpoczęciem sesji SMTP.
- Przeglądy ręczne obejmowały ponowne użycie istniejących zabezpieczeń, zapytania z parametrami, escapowanie w HTML, uprawnienia, ochronę POST, wyścig harmonogramów i wysyłanie tylko liczby oraz odsyłacza. Limit przeżywa restart, wpisy dochodzące w trakcie SMTP zostają na następny raz. Odrzucenie certyfikatu na loopback i pozytywny test w pamięci nie potwierdzają doręczenia u konkretnego operatora.
- Powiadomienia wymagają konfiguracji odbiorcy i dostawcy SMTP w chronionym .env serwera. Nie zmieniano serwera ani danych kont.
