from __future__ import annotations

# WAŻNE – notacja calowa
# ------------------------------------------------------------------
# Opisy zd.: wbudowany U+201D (”) bezpośrednio w stringu – NIE ruszać.
# Nowy kod (etykiety, f-stringi): używaj stałej INCH lub ” (U+201D).
# Nigdy gołego ASCII " w kontekście "..." – Edit tool zamienia go na
# U+201C/U+201D i psuje delimitery Pythona (SyntaxError).
# Edycja bloków z opisami (U+201D): TYLKO skrypt Python przez Bash.
# Edycja bloków bez opisów: Edit tool OK – single-quoted delimitery.
# ------------------------------------------------------------------

from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Iterable, List, Sequence
import re
import unicodedata

# Cal w etykietach generowanych przez kod – używaj tej stałej lub ”.
INCH = "”"  # U+201D RIGHT DOUBLE QUOTATION MARK

@dataclass(frozen=True)
class AbilityDefinition:
    slug: str
    name: str
    type: str
    description: str
    value_label: str | None = None
    value_type: str | None = None  # "number" or "text"
    value_choices: Sequence[str] | None = None
    blocked: bool = False
    # Tabela psujacych cech (SZOP s.5) -- ktore pasywne kwalifikuja sie jako
    # baza wariantu Aura / Rozkaz / Klatwa / Oznaczenie oraz znak +/- Rozkazu.
    aura_tak: bool = False
    rozkaz_tak: bool = False
    rozkaz_kierunek: str | None = None  # "+" | "-" | None
    klatwa_tak: bool = False
    oznaczenie_tak: bool = False
    zakres: str | None = None  # "model" | "pozytywna" | "negatywna"

    def display_name(self) -> str:
        if self.value_label:
            if self.slug in {"aura", "rozkaz", "klatwa", "oznaczenie"}:
                return f"{self.name}: {self.value_label}"
            return f"{self.name}({self.value_label})"
        return self.name


ABILITY_DEFINITIONS: List[AbilityDefinition] = [
    # Passive abilities
    AbilityDefinition(
        slug="bohater",
        name="Bohater",
        type="passive",
        description=(
            "Może być dołączony do dowolnego oddziału. "
            "Jeżeli w wyniku tego część oddziału będzie miała zdolności wpływające na cały oddział, przeciwnik wybiera czy są aktywne. "
            "Może wykonywać testy przegrupowania za cały oddział, ale oddział korzysta z obrony wybranej przez przeciwnika. "
            "Nie może zostać przywrócony do gry. "
            "Jego rozmiar jest traktowany jakby miał 2 razy mniejszą wytrzymałość."
        ),
    ),
    AbilityDefinition(
        slug="ochroniarz",
        name="Ochroniarz",
        type="passive",
        description=(
            "Bohater. Oddział może korzystać z twojej obrony. "
            "Kontrolujący nie może pokonywać innych modeli w oddziale."
        ),
    ),
    AbilityDefinition(
        slug="zasadzka",
        name="Zasadzka",
        type="passive",
        description=(
            "Nie rozstawia się przed grą. Podczas pierwszej rundy, zamiast normalnej "
            "aktywacji rozstaw w dowolnym miejscu więcej niż 2” od wroga. "
            "Nie kontroluje celów w pierwszej rundzie."
        ),
    ),
    AbilityDefinition(
        slug="zwiadowca",
        name="Zwiadowca",
        type="passive",
        description=(
            "Jeżeli nie rozstawiłeś przed tym oddziałem, oddziałów bez zdolności Zwiadowca lub Samolot, możesz raz ruszyć ten oddział o 6” zamiast rozstawić następny."
        ),
    ),
    AbilityDefinition(
        slug="odwody",
        name="Odwody",
        type="passive",
        description=(
            "Przed rozstawieniem podziel oddziały z tą zdolnością bez zdolności Zwiadowca, Zasadzka lub Rezerwa na dwie grupy."
            "Przeciwnik wybiera jedną z nich, a oddziały w niej zyskują zdolność Rezerwa."
        ),
    ),
    AbilityDefinition(
        slug="szybki",
        name="Szybki",
        type="passive",
        description="Porusza się o 4” więcej podczas pierwszej Szarży lub Manewru w aktywacji.",
    ),
    AbilityDefinition(
        slug="wolny",
        name="Wolny",
        type="passive",
        description="Porusza się o 2” mniej podczas pierwszej Szarży lub Manewru w aktywacji.",
    ),
    AbilityDefinition(
        slug="harcownik",
        name="Harcownik",
        type="passive",
        description="Przed Leczeniem możesz się ruszyć o 2”.",
    ),
    AbilityDefinition(
        slug="instynkt",
        name="Instynkt",
        type="passive",
        description=(
            "Rusza się zawsze w stronę najbliższego wroga i zawsze atakuje najbliższego wroga."
        ),
    ),
    AbilityDefinition(
        slug="nieruchomy",
        name="Nieruchomy",
        type="passive",
        description="Po rozstawieniu nie może się przemieszczać i nie może zostać Przyszpilony.",
    ),
    AbilityDefinition(
        slug="zwinny",
        name="Zwinny",
        type="passive",
        description="Ignoruje trudny i niebezpieczny teren.",
    ),
    AbilityDefinition(
        slug="niezgrabny",
        name="Niezgrabny",
        type="passive",
        description="Na trudnym i niebezpiecznym terenie wykonuje dodatkowy test trudnego terenu.",
    ),
    AbilityDefinition(
        slug="skok",
        name="Skok",
        type="passive",
        description="Ignoruje teren i jednostki podczas ruchu. Wciąż jest uznawany za przechodzący przez punkt końcowy.",
    ),
    AbilityDefinition(
        slug="samolot",
        name="Samolot",
        type="passive",
        description=(
            "Nie możesz aktywować oddziału bez tej zdolności, jeżeli masz nieaktywowany oddział z nią. "
            "Może ruszać się o maksymalnie 36”. Jako pierwszą akcję musi wykonać ruch i przemieścić co najmniej 24”. "
            "Nie może kontrolować punktów, szarżować, ani być celem szarży i broni Niebezpośredniej. "
            "Nie blokuje ruchu, ani widzenia innych jednostek. "
            "Ma osłonę, a jednostki strzelające do niego mają -12” zasięgu. Wysoki, Skok, Zwinny. "
            "Jeżeli jest Przyszpilony, odrzuca ten stan i wykonuje test trudnego terenu."
        ),
    ),
    AbilityDefinition(
        slug="wysoki",
        name="Wysoki",
        type="passive",
        description="Sprawdza linię wzroku jakby był na podwyższeniu.",
    ),
    AbilityDefinition(
        slug="masywny",
        name="Sekcje",
        type="passive",
        description=(
            "Cały oddział reprezentowany jest przez jeden model z wydzielonymi elementami, "
            "który może przyjmować rany ponad maksimum."
        ),
        blocked=True,
    ),
    AbilityDefinition(
        slug="nieustraszony",
        name="Nieustraszony",
        type="passive",
        description="Nie testuje przegrupowania, gdy oddział jest powyżej połowy początkowej wytrzymałości.",
    ),
    AbilityDefinition(
        slug="niestrudzony",
        name="Niestrudzony",
        type="passive",
        description="Może wykonywać tę samą akcję wielokrotnie w aktywacji.",
    ),

    AbilityDefinition(
        slug="ucieczka",
        name="Ucieczka",
        type="passive",
        description=(
            "Zanim zaczniesz być przyszpilony lub wyczerpany, możesz wykonać ruch."
        ),
        blocked=True,
    ),
    AbilityDefinition(
        slug="stracency",
        name="Straceńcy",
        type="passive",
        description="Po nieudanym teście przegrupowania wykonaj test trudnego terenu zamiast normalnych konsekwencji.",
        blocked=True,
    ),
    AbilityDefinition(
        slug="furia",
        name="Furia",
        type="passive",
        description="Podczas szarży naturalne 6 dają dodatkowe zwykłe trafienie.",
    ),
    AbilityDefinition(
        slug="przygotowanie",
        name="Planowanie",
        type="passive",
        description="Jeżeli jest Przygotowany, +1 do rzutów na trafienie.",
    ),
    AbilityDefinition(
        slug="kontra",
        name="Kontra",
        type="passive",
        description="Może wykonać kontratak przed atakami szarżującego oddziału, a ten przestaje być uznawany za szarżującego.",
    ),
    AbilityDefinition(
        slug="regeneracja",
        name="Regeneracja",
        type="passive",
        description=(
            "Przed przegrupowaniem odzyskujesz K3 rany, "
            "ale nie więcej, niż liczba straconych w tej aktywacji."
        ),
        blocked=True,
    ),
    AbilityDefinition(
        slug="dywersant",
        name="Dywersant",
        type="passive",
        description=(
            "Jeżeli jesteś bliżej strefy rozstawienia przeciwnika niż atakowany oddział, "
            "przed wykonaniem ataków przeciwnik wybiera, czy podwaja ich liczbę, czy zostaje Przyszpilony."
        ),
    ),
    AbilityDefinition(
        slug="szpica",
        name="Szpica",
        type="passive",
        description=(
            "Podczas ataku przeciwko oddziałom które nie rozpoczęły swojej aktywacji w tej turze, naturalne 6 dają dodatkowe zwykłe trafienie."
        ),
    ),
    AbilityDefinition(
        slug="delikatny",
        name="Delikatny",
        type="passive",
        description="Podczas testów obrony naturalna 6 nie oznacza automatycznego sukcesu.",
    ),
    AbilityDefinition(
        slug="niewrazliwy",
        name="Niewrażliwy",
        type="passive",
        description="Podczas testów obrony naturalna 5 daje automatyczny sukces.",
    ),
    AbilityDefinition(
        slug="maskowanie",
        name="Maskowanie",
        type="passive",
        description="Ma osłonę, gdy jest dalej niż 2\" od wrogów.",
    ),
    AbilityDefinition(
        slug="waagh",
        name="Osamotnienie",
        type="passive",
        description=(
            "Jeżeli twój oddział ma poniżej połowy początkowej wytrzymałości i nie ma innego "
            "przyjaznego oddziału z tą zdolnością w zasięgu 12”, twoje ataki mają Siłę mniejszą o 1, a "
            "ataki przeciw tobie mają Siłę większą o 1."
        ),
        blocked=True,
    ),
    AbilityDefinition(
        slug="ostrozny",
        name="Ostrożny",
        type="passive",
        description="Jeżeli nie ma wrogów w zasięgu 12” od oddziału modelu, +1 do rzutów na trafienie.",
    ),
    AbilityDefinition(
        slug="tarcza",
        name="Tarcza",
        type="passive",
        description="+1 do testów obrony, gdy nie jest przyszpilony.",
    ),
    AbilityDefinition(
        slug="okopany",
        name="Okopany",
        type="passive",
        description="+1 do testów obrony, gdy ma osłonę z terenu.",
    ),
    AbilityDefinition(
        slug="zdobywca",
        name="Zdobywca",
        type="passive",
        description="Możesz ignorować wrogie oddziały bez tej zdolności podczas sprawdzania celów misji.",
    ),
    AbilityDefinition(
        slug="transport",
        name="Transport",
        type="aura",
        description=(
            "Przyjazne oddziały o łącznej wytrzymałości do X mogą zostać transportowane przez ten oddział. Jeżeli "
            "oddział ma kilka modeli z Transport(X), ich pojemność sumuje się. Transportowany oddział jako swoją "
            "akcję może zostać rozstawiony: wszystkie jego modele muszą zostać ustawione w odległości do 2″ od "
            "dowolnych modeli z Transport w tym oddziale. Następnie przestaje być transportowany. Oddział, którego "
            "wszystkie modele znajdują się do 2″ od modelu z Transport, może jako swoją akcję zostać zdjęty z planszy"
            " i stać się transportowany, jeżeli dostępna pojemność na to pozwala. Jeżeli część modeli "
            "transportującego oddziału zostanie zniszczona, transportowane oddziały mogą tymczasowo przekraczać jego "
            "pojemność. Jeżeli ostatni model z Transport z oddziału zostanie zniszczony, wszystkie transportowane "
            "oddziały muszą zostać przed jego usunięciem rozstawione jak wyżej i stają się Wyczerpane. Jeżeli cały "
            "transportujący oddział został zniszczony nadmiarowe rany przechodzą po jednej na właśnie rozstawione "
            "oddziały. Jeżeli transportujący oddział wykona podwójny ruch lub początkowy ruch zdolności Samolot, "
            "wszystkie transportowane oddziały zostają Przyszpilone. Transportowane oddziały są rozstawiane razem z "
            "transporterem, w jednej aktywacji i muszą mieć te same zdolności wpływające na Rozstawienie."
        ),
        value_label="X",
        value_type="number",
    ),
    AbilityDefinition(
        slug="platforma_strzelecka",
        name="Platforma strzelecka",
        type="passive",
        description=(
            "Jak Transport(X)t, ale odziały mogą strzelać tak jakby znajdowały się w miejscu transportera."
        ),
        value_label="X",
        value_type="number",
        blocked=True,
    ),
    AbilityDefinition(
        slug="otwarty_transport",
        name="Otwarty transport",
        type="passive",
        description=(
            "Jak Platforma strzelecka(X), ale odziały mogą zostać Wyczerpana, aby zaatakować wręcz razem z Transporterem. "
            "Mogą również być atakowane jakby były w miejscu transportera i w osłonie."
        ),
        value_label="X",
        value_type="number",
        blocked=True,
    ),
    AbilityDefinition(
        slug="straznik",
        name="Strażnik",
        type="passive",
        description="Możesz przerwać w aktywacji przeciwnika, aby wykonać Ostrzał. Następnie twój oddział zostaje wyczerpany.",
    ),
    AbilityDefinition(
        slug="bastion",
        name="Bastion",
        type="passive",
        description="Nie zostajesz wyczerpany po kontrataku.",
    ),
    AbilityDefinition(
        slug="parowanie",
        name="Parowanie",
        type="passive",
        description="Ma osłonę podczas walki wręcz.",
    ),
    AbilityDefinition(
        slug="zemsta",
        name="Zemsta",
        type="passive",
        description=(
            "Nie przydzielaj ran od razu, tylko przed Leczeniem w aktywacji tego oddziału. "
            "Przeciwnik przydziela rany w zwykłym momencie, ale nie może używać wcześniej przydzielonych ran."
        ),
    ),
    AbilityDefinition(
        slug="strzela",
        name="Strzela",
        type="passive",
        description="Atakuje na dystans z Jakością X.",
        value_label="X",
        value_type="number",
        value_choices=("2", "3", "4", "5", "6"),
    ),
    AbilityDefinition(
        slug="walczy",
        name="Walczy",
        type="passive",
        description="Atakuje wręcz z Jakością X.",
        value_label="X",
        value_type="number",
        value_choices=("2", "3", "4", "5", "6"),
    ),
    AbilityDefinition(
        slug="dobrze_strzela",
        name="Dobrze strzela",
        type="passive",
        description="Atakuje na dystans z jakością 4.",
    ),
    AbilityDefinition(
        slug="zle_strzela",
        name="Źle strzela",
        type="passive",
        description="Atakuje na dystans z jakością 5.",
    ),
    AbilityDefinition(
        slug="cierpliwy",
        name="Cierpliwy",
        type="passive",
        description="Masz +1 do rzutów obrony, jeżeli nie rozpocząłeś swojej aktywacji w tej rundzie.",
    ),
    AbilityDefinition(
        slug="odrodzenie",
        name="Odrodzenie",
        type="passive",
        description=(
            "Na koniec aktywacji rzuć tyloma kośćmi, ile ran może odzyskać oddział. "
            "Za każdy wynik 4+ odzyskuje jedną ranę."
        ),
    ),
    AbilityDefinition(
        slug="rezerwa",
        name="Rezerwa",
        type="passive",
        description=(
            "Jak zasadzka, ale 12” od Twojej krawędzi stołu (jeżeli nie określają jej zasady rozstawienia wybiera przeciwnik na początku pierwszej rundy)"
        ),
    ),
    AbilityDefinition(
        slug="wrak",
        name="Wrak",
        type="passive",
        description=(
            "Gdy zostaniesz pokonany teren który zajmujesz do końca bitwy uznawany jest niebezpieczny i trudny oraz osłonę."
        ),
    ),
    AbilityDefinition(
        slug="roj",
        name="Rój",
        type="passive",
        description=(
            "Gdy ten odział jest celem, ignoruj zdolność Zabójczy na broni,"
            "ale bronie z Rozprysk(X), działają zawsze z pełną efektywnością."
        ),
    ),
    AbilityDefinition(
        slug="zwrot",
        name="Zwrot",
        type="passive",
        description=(
            "Na końcu ruchu w swojej aktywacji wybiera w która stronę jest zwrócony (nie może tego zmienić poza swoją aktywacją). "
            "Jego usytuowanie wyznacza 4 nakładające się strefy, każda o kącie 180’: przód, tył, lewo, prawo."
            "Jeżeli oddział który go atakuje jest cały w tylnej strefie, otrzymuje -1 do obrony."
            "Co najmniej połowa jego broni musi być przypisana do strefy i może atakować tylko cele które w pełni się w niej znajdują. Pozostałe muszą atakować jeden oddział."
        ),
    ),
    AbilityDefinition(
        slug="mistrzostwo",
        name="Mistrzostwo",
        type="passive",
        description="Każda twoja broń ma zdolność X.",
        value_label="X",
        value_type="text",
    ),
    # Active abilities
    AbilityDefinition(
        slug="mag",
        name="Mag",
        type="active",
        description=(
            "Otrzymuje X żetonów mocy na początku każdej rundy, do maksymalnie 2X. Magowie w oddziale współdzielą żetony. "
            "Armia ma wspólną listę 6 zdolności lub ataków. "
            "W momencie gdy możesz skorzystać z jednej z nich, wydaj przypisaną liczbę żetonów "
            "i wykonaj test o przypisanej trudności. Przy sukcesie rozstrzygnij jego efekt. Jedna próba na czar na aktywację. "
        ),
        value_label="X",
        value_type="number",
    ),
    AbilityDefinition(
        slug="przekaznik",
        name="Przekaźnik",
        type="active",
        description="Raz na rundę, gdy Mag w zasięgu 12” rzuca czar, może go rzucić z twojej pozycji z +1 do rzutu.",
        blocked=True,
    ),
    AbilityDefinition(
        slug="koordynacja",
        name="Koordynacja",
        type="active",
        description="Przeciwnik pomija swoją następną aktywację.",
        blocked=True,
    ),
    AbilityDefinition(
        slug="latanie",
        name="Łatanie",
        type="active",
        description="Na końcu towjej aktywacji oddział w zasięgu 2” odzyskuje k3 rany.",
    ),
    AbilityDefinition(
        slug="mobilizacja",
        name="Mobilizacja",
        type="active",
        description="Oddział w zasięgu 12” przestaje być przyszpilony.",
        blocked=True,
    ),
    AbilityDefinition(
        slug="przepowiednia",
        name="Przepowiednia",
        type="active",
        description=(
            "Wybierz oddział przeciwnika, który zostanie aktywowany jako następny, jeżeli to możliwe."
        ),
        blocked=True,
    ),
    AbilityDefinition(
        slug="presja",
        name="Presja",
        type="active",
        description="Odział w zasięgu 12” przestaje być wyczerpany.",
        blocked=True,
    ),
    AbilityDefinition(
        slug="usprawnienie",
        name="Usprawnienie",
        type="active",
        description=(
            "Przerwij, aby oddział w zasięgu 12” do końca aktywacji zwiększył Siłę wszystkich swoich broni o 1."
        ),
        blocked=True,
    ),
    AbilityDefinition(
        slug="rozkaz",
        name="Rozkaz",
        type="active",
        description="Raz na rundę możesz przerwać, aby odział w zasięgu 12” od teraz do końca aktywacji (nie)miał zdolność X.",
        value_label="Zdolność",
        value_type="text",
    ),
    AbilityDefinition(
        slug="klatwa",
        name="Klątwa",
        type="active",
        description="Raz na rundę możesz przerwać, aby wrogi oddział w zasięgu 12” od teraz do końca aktywacji (nie)miał zdolność X.",
        value_label="Zdolność",
        value_type="text",
    ),
    AbilityDefinition(
        slug="oznaczenie",
        name="Oznaczenie",
        type="active",
        description=(
            "Raz na rundę możesz przerwać, aby sojuszniczy oddział który atakuje oddział w zasięgu 12” "
            "od teraz do końca aktywacji (nie)miał zdolność X."
        ),
        value_label="Zdolność",
        value_type="text",
    ),
    AbilityDefinition(
        slug="demoralizacja",
        name="Demoralizacja",
        type="active",
        description=(
            "Raz na rundę możesz przerwać, aby wrogi oddział "
            f"w zasięgu 12{INCH} wykonał test Przegrupowania."
        ),
    ),
    # Aura abilities
    AbilityDefinition(
        slug="aura",
        name="Aura",
        type="aura",
        description="Przydziel oddziałom w zasięgu wybraną zdolność. Wariant o zasięgu 12” jest dwukrotnie silniejszy.",
        value_label="Zdolność",
        value_type="text",
    ),
    AbilityDefinition(
        slug="radio",
        name="Radio",
        type="aura",
        description="Jeżeli model w twoim oddziale wydaje rozkaz, może wybrać oddział odległy o 24” który też ma radio.",
    ),
    AbilityDefinition(
        slug="ociezalosc",
        name="Ociężałość",
        type="aura",
        description="Teren w zasięgu 12” jest uznawany za trudny dla wrogich oddziałów.",
    ),
    AbilityDefinition(
        slug="spaczenie",
        name="Spaczenie",
        type="aura",
        description="Teren w zasięgu 12” jest uznawany za niebezpieczny dla wrogich oddziałów.",
    ),
    AbilityDefinition(
        slug="ratownik",
        name="Ratownik",
        type="aura",
        description=(
            "W aktywacji w której twój oddział otrzymał rany, leczy jedną ranę. "
            "Jeżeli na końcu swojej aktywacji oddział ma dwóch ratowników i jest Przygotowany leczy jedną ranę. "
            "Nie kumulatywne."
        ),
    ),
    AbilityDefinition(
        slug="meczennik",
        name="Męczennik",
        type="active",
        description="W twojej aktywacji możesz zostać eliminowany, aby twój oddział odzyskał liczbę ran równą twojej wytrzymałości.",
    ),
    # Weapon abilities
    AbilityDefinition(
        slug="rozprysk",
        name="Rozprysk",
        type="weapon",
        description="Przed wykonaniem testów obrony liczba trafień jest mnożona przez X, ale nie więcej, niż jest modeli w atakowanym oddziale.",
        value_label="X",
        value_type="number",
        value_choices=("2", "3", "6"),
    ),
    AbilityDefinition(
        slug="zabojczy",
        name="Zabójczy",
        type="weapon",
        description=(
            "Zamiast jednej zadaj X ran, ale nie więcej niż najniższa, jeżeli przydziela obrońca, "
            "lub najwyższa, jeżeli przydziela atakujący, wytrzymałość w oddziale."
        ),
        value_label="X",
        value_type="number",
        value_choices=("2", "3", "6"),
    ),
    AbilityDefinition(
        slug="niebezposredni",
        name="Niebezpośredni",
        type="weapon",
        description="Nie wymaga linii wzroku.",
    ),
    AbilityDefinition(
        slug="artyleria",
        name="Artyleria",
        type="weapon",
        description=(
            "Każdy oddział w zasięgu 12” od sojuszniczego oddziału jest w zasięgu tej broni."
        ),
    ),
    AbilityDefinition(
        slug="impet",
        name="Impet",
        type="weapon",
        description="+1 do Siły podczas szarży.",
    ),
    AbilityDefinition(
        slug="namierzanie",
        name="Namierzanie",
        type="weapon",
        description="Ignoruje osłonę i negatywne modyfikatory do rzutów na trafienie i do zasięgu.",
    ),
    AbilityDefinition(
        slug="zuzywalny",
        name="Zużywalny",
        type="weapon",
        description=(
            "Można użyć tylko raz na grę. "
            "Limit jeden rodzaj broni z tą zdolnością na oddział."
        ),
    ),
    AbilityDefinition(
        slug="niezawodny",
        name="Niezawodny",
        type="weapon",
        description="Atakuje z jakością 2+.",
    ),
    AbilityDefinition(
        slug="nieporeczny",
        name="Nieporęczny",
        type="weapon",
        description="Nie może atakować oddziałów w zasięgu 12”.",
    ),
    AbilityDefinition(
        slug="rozrywajacy",
        name="Podwójny",
        type="weapon",
        description="Naturalne 6 na trafienie dają dodatkowe normalne trafienie.",
    ),
    AbilityDefinition(
        slug="precyzyjny",
        name="Precyzyjny",
        type="weapon",
        description="Atakujący rozdziela rany.",
    ),
    AbilityDefinition(
        slug="przebijajaca",
        name="Przebijająca",
        type="weapon",
        description="Każde trafienie zadaje liczbę ran równą wynikowi kostki obrony.",
    ),
    AbilityDefinition(
        slug="szturmowa",
        name="Szturmowa",
        type="weapon",
        description="Można nią wykonywać ataki wręcz.",
    ),
    AbilityDefinition(
        slug="finezja",
        name="Finezja",
        type="weapon",
        description=(
            "Wynik udanego rzutu na trafienie możesz traktować "
            "jak wynik rzutu na obronę."
        ),
    ),
    AbilityDefinition(
        slug="brutalny",
        name="Brutalny",
        type="weapon",
        description="W teście obrony nie ma automatycznych sukcesów.",
    ),
    AbilityDefinition(
        slug="podkrecenie",
        name="Podkręcenie",
        type="weapon",
        description="W ostatniej rundzie wykonuje podwójną liczbę ataków.",
    ),
    AbilityDefinition(
        slug="burzaca",
        name="Przełamanie",
        type="weapon",
        description="Jeżeli cel jest w zasięgu celu misji, wykonuje podwójną liczbę ataków.",
    ),
    AbilityDefinition(
        slug="unik",
        name="Przewidywalny",
        type="weapon",
        description="Jeżeli cel jest Przyszpilony, wykonuje podwójną liczbę ataków.",
    ),
    AbilityDefinition(
        slug="sterowany",
        name="Sterowany",
        type="weapon",
        description=(
            "Zanim wykonasz atak tą bronią, dla każdego powiązanego znacznika "
            "ustaw go w zasięgu broni od jego obecnej pozycji albo wykonaj atak z jego pozycji i go odrzuć. "
            "Następnie wykonaj zwykły atak albo ustaw nowy znacznik w zasięgu. "
            "Możesz mieć dwa znaczniki na planszy, są wspólne dla całego oddziału. Po wystawianiu rozstaw jeden znacznik."
        ),
    ),
    AbilityDefinition(
        slug="porazenie",
        name="Porażenie",
        type="weapon",
        description="Podczas sprawdzania kto wygrał walkę wręcz, rany zadane tą bronią liczą się podwójnie.",
    ),
    AbilityDefinition(
        slug="zguba",
        name="Zguba",
        type="weapon",
        description=(
            "Licz rany otrzymane taką bronią. "
            "Modele pokonane przez przydzielenie pierwszych ran do tej liczby nie mogą wrócić do gry."
        ),
    ),
    AbilityDefinition(
        slug="dezintegracja",
        name="Dezintegracja",
        type="weapon",
        description="Naturalne 6 na trafienie ranią bez rzutu na obronę.",
    ),

]


_PASSIVE_DAMAGE_TAGS: dict[str, dict] = {
    "bastion": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='-', oznaczenie_tak=True, zakres='pozytywna'),
    "cierpliwy": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='-', zakres='model'),
    "delikatny": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='-', klatwa_tak=True, zakres='model'),
    "dywersant": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='+', oznaczenie_tak=True, zakres='pozytywna'),
    "furia": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='+', oznaczenie_tak=True, zakres='model'),
    "harcownik": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='+', zakres='pozytywna'),
    "instynkt": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='+', klatwa_tak=True, zakres='negatywna'),
    "kontra": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='-', zakres='pozytywna'),
    "skok": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='+', zakres='pozytywna'),
    "maskowanie": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='-', zakres='pozytywna'),
    "mistrzostwo": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='+', oznaczenie_tak=True, zakres='pozytywna'),
    "niestrudzony": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='+', oznaczenie_tak=True, zakres='pozytywna'),
    "nieruchomy": dict(klatwa_tak=True, zakres='negatywna'),
    "nieustraszony": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='-', zakres='pozytywna'),
    "niewrazliwy": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='+', zakres='model'),
    "niezgrabny": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='+', klatwa_tak=True, zakres='negatywna'),
    "okopany": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='-', zakres='pozytywna'),
    "ostrozny": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='+', oznaczenie_tak=True, zakres='model'),
    "parowanie": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='-', zakres='pozytywna'),
    "przygotowanie": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='+', oznaczenie_tak=True, zakres='model'),
    "stracency": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='-', zakres='pozytywna'),
    "straznik": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='+', zakres='pozytywna'),
    "szybki": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='+', zakres='pozytywna'),
    "wolny": dict(aura_tak=True, klatwa_tak=True, zakres='negatywna'),
    "tarcza": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='-', zakres='model'),
    "zdobywca": dict(aura_tak=True, zakres='pozytywna'),
    "zwinny": dict(aura_tak=True, rozkaz_tak=True, rozkaz_kierunek='+', zakres='pozytywna'),
}

_unknown_tag_slugs = set(_PASSIVE_DAMAGE_TAGS) - {_d.slug for _d in ABILITY_DEFINITIONS}
if _unknown_tag_slugs:
    # Not an assert: picker filtering depends on these tags, and -O strips asserts.
    raise ValueError(
        "_PASSIVE_DAMAGE_TAGS zawiera slug bez definicji: " + str(_unknown_tag_slugs)
    )
ABILITY_DEFINITIONS = [
    replace(_d, **_PASSIVE_DAMAGE_TAGS[_d.slug]) if _d.slug in _PASSIVE_DAMAGE_TAGS else _d
    for _d in ABILITY_DEFINITIONS
]


def all_definitions() -> Sequence[AbilityDefinition]:
    return ABILITY_DEFINITIONS


def definitions_by_type(ability_type: str) -> List[AbilityDefinition]:
    return [ability for ability in ABILITY_DEFINITIONS if ability.type == ability_type]


# Statyczny indeks slug -> definicja (tabela definicji jest niezmienna po
# imporcie) — zamiast liniowego skanu przy każdym wywołaniu (hot path eksportu).
_DEFINITION_BY_SLUG: dict[str, "AbilityDefinition"] = {
    ability.slug: ability for ability in ABILITY_DEFINITIONS
}


@lru_cache(maxsize=256)
def find_definition(slug: str, language: str = 'pl') -> AbilityDefinition | None:
    definition = _DEFINITION_BY_SLUG.get(slug)
    if definition is not None and language == 'en':
        from ..i18n import ABILITY_TRANSLATIONS
        texts = ABILITY_TRANSLATIONS.get(slug)
        if texts:
            return replace(definition, name=texts['name'], description=texts['description'])
    return definition


def display_with_value(definition: AbilityDefinition, value: str | None, language: str = 'pl') -> str:
    definition = find_definition(definition.slug, language) or definition
    mastery = find_definition('mistrzostwo', language).name
    if definition.slug == "mistrzostwo":
        value_text = (value or "").strip()
        weapon_slug = slug_for_name(value_text) or value_text
        weapon_def = find_definition(weapon_slug, language) if weapon_slug else None
        weapon_label = weapon_def.name if weapon_def else value_text
        return f"{definition.name}({weapon_label})" if weapon_label else definition.display_name()
    if definition.slug in {"rozkaz", "klatwa", "oznaczenie"}:
        value_text = (value or "").strip()
        if value_text.startswith("mistrzostwo:"):
            weapon_slug = value_text[len("mistrzostwo:"):].strip()
            weapon_def = find_definition(weapon_slug, language)
            weapon_label = weapon_def.name if weapon_def else weapon_slug
            return f"{definition.name}: {mastery}: {weapon_label}" if weapon_label else f"{definition.name}: {mastery}"
        ability_slug = slug_for_name(value_text) or value_text
        ability_def = find_definition(ability_slug, language) if ability_slug else None
        ability_label = ability_def.name if ability_def else value_text
        return f"{definition.name}: {ability_label}" if ability_label else definition.display_name()
    if definition.slug == "aura":
        value_text = (value or "").strip()
        if value_text.startswith("mistrzostwo:"):
            parts = value_text.split("|", 1)
            weapon_slug = parts[0][len("mistrzostwo:"):].strip()
            aura_range_str = parts[1].strip() if len(parts) == 2 else ""
            is_long_range = aura_range_str.strip() == "12"
            prefix = f'{definition.name}(12")' if is_long_range else definition.name
            weapon_def = find_definition(weapon_slug, language)
            weapon_label = weapon_def.name if weapon_def else weapon_slug
            return f"{prefix}: {mastery}: {weapon_label}" if weapon_label else f"{prefix}: {mastery}"
        ability_ref = ""
        aura_range = ""
        if value_text:
            parts = value_text.split("|", 1)
            if len(parts) == 2:
                ability_ref = parts[0].strip()
                aura_range = parts[1].strip()
            else:
                ability_ref = value_text
        ability_slug = slug_for_name(ability_ref) or ability_ref
        ability_def = find_definition(ability_slug, language) if ability_slug else None
        ability_label = ability_def.name if ability_def else ability_ref
        range_text = aura_range.strip() if aura_range else ""
        normalized_range = range_text.replace("\"", "").replace("”", "").strip()
        is_long_range = normalized_range == "12"
        prefix = f"{definition.name}(12\")" if is_long_range else definition.name
        if ability_label:
            return f"{prefix}: {ability_label}"
        return definition.display_name() if not is_long_range else f"{prefix}: {definition.value_label or ''}".rstrip(": ")
    if not definition.value_label:
        return definition.name if not value else f"{definition.name} {value}".strip()
    value_text = (value or '').strip()
    if not value_text:
        return definition.display_name()
    return f"{definition.name}({value_text})"


def description_with_value(definition: AbilityDefinition, value: str | None, language: str = 'pl') -> str:
    definition = find_definition(definition.slug, language) or definition
    from ..i18n import translate
    mastery = find_definition('mistrzostwo', language).name
    if not definition or not definition.description:
        return ""

    description = definition.description
    value_text = (value or "").strip()

    if not value_text:
        return description

    if definition.slug == "mistrzostwo":
        weapon_slug = slug_for_name(value_text) or value_text
        weapon_def = find_definition(weapon_slug, language) if weapon_slug else None
        weapon_label = weapon_def.name if weapon_def else value_text
        weapon_description = (weapon_def.description or "").strip() if weapon_def else ""
        replaced = description.replace("X", weapon_label)
        if weapon_description:
            return f"{replaced.strip()} ({weapon_description})".strip()
        return replaced.strip()

    if definition.slug in {"rozkaz", "klatwa", "oznaczenie"}:
        if value_text.startswith("mistrzostwo:"):
            weapon_slug = value_text[len("mistrzostwo:"):].strip()
            weapon_def = find_definition(weapon_slug, language)
            weapon_label = weapon_def.name if weapon_def else weapon_slug
            weapon_description = (weapon_def.description or "").strip() if weapon_def else ""
            replaced = description.replace("X", f"{mastery}({weapon_label})")
            if weapon_description:
                return f"{replaced.strip()} ({weapon_description})".strip()
            return replaced.strip()
        ability_slug = slug_for_name(value_text) or value_text
        ability_def = find_definition(ability_slug, language) if ability_slug else None
        ability_label = ability_def.name if ability_def else value_text
        ability_description = (ability_def.description or "").strip() if ability_def else ""
        replaced = description.replace("X", ability_label)
        if ability_description:
            return f"{replaced.strip()} ({ability_description})".strip()
        return replaced.strip()

    if definition.slug == "aura":
        if value_text.startswith("mistrzostwo:"):
            parts = value_text.split("|", 1)
            weapon_slug = parts[0][len("mistrzostwo:"):].strip()
            range_ref = parts[1].strip() if len(parts) == 2 else ""
            weapon_def = find_definition(weapon_slug, language)
            weapon_label = weapon_def.name if weapon_def else weapon_slug
            weapon_description = (weapon_def.description or "").strip() if weapon_def else ""
            range_clean = range_ref.strip()
            prefix = (
                'Modele w oddziałach w zasięgu 12" otrzymują zdolność:'
                if range_clean == "12"
                else "Modele w twoim oddziale otrzymują zdolność:"
            )
            detail = f"{mastery}({weapon_label})"
            if weapon_description:
                detail += f" ({weapon_description})"
            return f"{translate(prefix, language)} {detail}".strip()
        ability_ref = ""
        range_ref = ""
        parts = value_text.split("|", 1)
        if len(parts) == 2:
            ability_ref, range_ref = parts[0].strip(), parts[1].strip()
        else:
            ability_ref = value_text
        ability_slug = slug_for_name(ability_ref) or ability_ref
        ability_def = find_definition(ability_slug, language) if ability_slug else None
        ability_description = ability_def.description if ability_def else ""
        range_clean = range_ref.replace("\"", "").replace("”", "").strip()
        prefix = (
            'Modele w oddziałach w zasięgu 12\" otrzymują zdolność:'
            if range_clean == "12"
            else "Modele w twoim oddziale otrzymują zdolność:"
        )
        detail = ability_description.strip() or description
        return f"{translate(prefix, language)} {detail}".strip()

    return description.replace("2X", f"2 × {value_text}").replace("X", value_text)


def combined_description(
    definition: AbilityDefinition | None,
    value: str | None,
    ability_description: str | None = None,
    language: str = 'pl',
) -> str:
    parts: list[str] = []
    if definition:
        desc = description_with_value(definition, value, language)
        if desc:
            parts.append(desc.strip())
    extra = (ability_description or "").strip()
    if extra and definition and extra == (definition.description or "").strip():
        extra = ""
    if extra:
        parts.append(extra)
    return " ".join(part for part in parts if part).strip()


def to_dict(definition: AbilityDefinition) -> dict:
    return {
        "slug": definition.slug,
        "name": definition.name,
        "display_name": definition.display_name(),
        "type": definition.type,
        "description": definition.description,
        "value_label": definition.value_label,
        "value_type": definition.value_type,
        "requires_value": definition.value_label is not None,
        "value_choices": list(definition.value_choices) if definition.value_choices else [],
        "aura_tak": definition.aura_tak,
        "rozkaz_tak": definition.rozkaz_tak,
        "rozkaz_kierunek": definition.rozkaz_kierunek,
        "klatwa_tak": definition.klatwa_tak,
        "oznaczenie_tak": definition.oznaczenie_tak,
        "zakres": definition.zakres,
    }


def iter_definitions(slugs: Iterable[str]) -> List[AbilityDefinition]:
    found: List[AbilityDefinition] = []
    for slug in slugs:
        definition = find_definition(slug)
        if definition:
            found.append(definition)
    return found


def _ascii_letters(value: str) -> str:
    result: list[str] = []
    for char in value:
        if unicodedata.combining(char):
            continue
        if ord(char) < 128:
            result.append(char)
            continue
        name = unicodedata.name(char, "")
        if "LETTER" in name:
            base = name.split("LETTER", 1)[1].strip()
            if " WITH " in base:
                base = base.split(" WITH ", 1)[0].strip()
            if " SIGN" in base:
                base = base.split(" SIGN", 1)[0].strip()
            if " DIGRAPH" in base:
                base = base.split(" DIGRAPH", 1)[0].strip()
            tokens = base.split()
            if len(tokens) > 1 and len(tokens[-1]) == 1:
                base = tokens[-1]
            else:
                base = base.replace(" ", "")
            if not base:
                continue
            if "SMALL" in name:
                result.append(base.lower())
            else:
                result.append(base.upper())
        # Ignore characters without a useful letter mapping.
    return "".join(result)


@lru_cache(maxsize=4096)
def _normalize(text: str | None) -> str:
    if not text:
        return ""
    value = unicodedata.normalize("NFKD", str(text))
    value = _ascii_letters(value)
    value = value.replace("-", " ").replace("_", " ")
    value = re.sub(r"\s+", " ", value.strip())
    return value.casefold()


ABILITY_ALIASES = {
    _normalize("nieustepliwy"): "przygotowanie",
    _normalize("Waagh!"): "waagh",  # import dawnych nazw wycofanej zdolności
}


# Statyczny indeks: znormalizowany tekst (slug/nazwa/nazwa-z-wartoscia) -> slug.
# Pierwsza pasujaca definicja wygrywa (setdefault) — zgodnie z dawnym skanem.
# Zamienia O(definicje x 3 normalizacje) przy KAZDYM wywolaniu na jedno
# znormalizowanie wejscia + O(1) lookup (hot path eksportu/kalkulacji kosztow).
_SLUG_BY_TEXT: dict[str, str] = {}
for _definition in ABILITY_DEFINITIONS:
    for _text in (_definition.slug, _definition.name, _definition.display_name()):
        _normalized_text = _normalize(_text)
        if _normalized_text:
            _SLUG_BY_TEXT.setdefault(_normalized_text, _definition.slug)


def slug_for_name(text: str | None) -> str | None:
    if not text:
        return None
    normalized = _normalize(text)
    if not normalized:
        return None
    alias = ABILITY_ALIASES.get(normalized)
    if alias:
        return alias
    return _SLUG_BY_TEXT.get(normalized)
