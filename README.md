# podpisz

Automatyzacja podpisu zaufanego (mObywatel) na [podpis.gov.pl](https://podpis.gov.pl):
wgrywa PDF, przechodzi proces podpisywania w przeglądarce i zapisuje podpisany plik.
Przeglądarką steruje Playwright (CDP) w osobnym profilu Chrome/Chromium, żeby nie
ruszać codziennej przeglądarki.

## Instalacja

```bash
pip install .
playwright install chromium   # tylko jeśli nie używasz własnego Chrome/Chromium
```

Wymagania: Python ≥ 3.11; macOS (Google Chrome) albo Linux (Chromium, np. flatpak na Steam Decku).

## Użycie

```bash
podpisz pismo.pdf          # podpisuje i zapisuje podpisany PDF
podpisz a.pdf b.pdf c.pdf  # do 5 plików naraz: jeden upload, jeden kod QR
podpisz pismo.pdf --tylko-stempel   # tylko ustaw stempel i zatrzymaj się (bez podpisu)
podpisz --help             # położenie pola podpisu (--x/--y w mm) i pozostałe opcje
```

**Kilka plików (do 5).** podpis.gov.pl przyjmuje do 5 plików w jednej sesji
(≤ 25 MB łącznie). Narzędzie wgrywa je jednym uploadem, ustawia stempel w każdym
(po kolei, w osobnym podglądzie; pozycję zatwierdzasz „Zapisz”), a jeden skan QR
w mObywatelu podpisuje wszystkie. Każdy plik pobiera się osobno jako
`<nazwa>_podpisany.pdf`. Więcej niż 5 plików kończy się błędem.

**Pozycja stempla** jest wykrywana z PDF-a: kotwicą jest formuła
`/dokument podpisany elektronicznie/` pod nazwiskiem, a stempel trafia w środek
pustego pola między pożegnaniem a nazwiskiem. Bez kotwicy — `--x/--y`.

Logowanie przez mObywatel wymaga ręcznego potwierdzenia w aplikacji na telefonie.
Sesja przeglądarki leży w katalogu `profile/` (wykluczonym z gita; zawiera ciasteczka
gov.pl, więc nigdy go nie commituj).

## Bezpieczeństwo — prosto

Żeby `podpisz` mógł sam klikać na stronie podpisu, przeglądarka otwiera
„furtkę sterowniczą" (port debugowania, CDP), a program wchodzi przez nią do
środka. Ta furtka **nie ma hasła**.

**Co może się stać:** inny program albo użytkownik na tym samym komputerze
mógłby wejść tą furtką, przejąć przeglądarkę razem z Twoim zalogowaniem na
gov.pl i spróbować podpisać coś w Twoim imieniu. Samo wejście nie wystarczy:
podpis trzeba jeszcze zatwierdzić w aplikacji mObywatel na telefonie.

**Kiedy to realne:**
- na własnym komputerze, gdzie nikt obcy nie ma konta — praktycznie wcale;
- na serwerze dzielonym z innymi albo gdy na maszynie działa już złośliwy
  program — tak.

**Co robi narzędzie:** furtka jest dostępna tylko z tego samego komputera
(127.0.0.1), nie z sieci, a katalog z zapisaną sesją ma uprawnienia 0700
(czyta go tylko właściciel).

**Co radzimy:** używaj na własnym komputerze, nie na współdzielonym
serwerze, i zamykaj przeglądarkę po podpisaniu — zamknięta nie ma furtki.

## Uwaga

Narzędzie automatyzuje zewnętrzną stronę, która może się zmienić. Selektory w
`src/podpisywacz/podpis.py` mogą wymagać poprawek. Używasz go na własną odpowiedzialność,
a podpis składasz własnym kontem.
