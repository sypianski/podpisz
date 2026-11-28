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
podpisz --help             # położenie pola podpisu (--x/--y w mm) i pozostałe opcje
```

Logowanie przez mObywatel wymaga ręcznego potwierdzenia w aplikacji na telefonie.
Sesja przeglądarki leży w katalogu `profile/` (wykluczonym z gita; zawiera ciasteczka
gov.pl, więc nigdy go nie commituj).

## Bezpieczeństwo

Przeglądarka startuje z portem debugowania CDP (`--remote-debugging-port`,
nasłuch tylko na 127.0.0.1), a narzędzie dołącza się do niej przez ten port.
Port nie ma uwierzytelniania: **każdy lokalny proces (i użytkownik) może
sterować tą przeglądarką, w tym zalogowaną sesją gov.pl.** Używaj na własnej
maszynie, nie na współdzielonym serwerze; po podpisaniu zamknij przeglądarkę.
Katalog profilu ma uprawnienia 0700.

## Uwaga

Narzędzie automatyzuje zewnętrzną stronę, która może się zmienić. Selektory w
`src/podpisywacz/podpis.py` mogą wymagać poprawek. Używasz go na własną odpowiedzialność,
a podpis składasz własnym kontem.
