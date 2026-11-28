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

## Uwaga

Narzędzie automatyzuje zewnętrzną stronę, która może się zmienić. Selektory w
`src/podpisywacz/podpis.py` mogą wymagać poprawek. Używasz go na własną odpowiedzialność,
a podpis składasz własnym kontem.
