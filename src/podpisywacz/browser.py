"""Podłącza się do przeglądarki przez CDP.

macOS: dedykowany Google Chrome (omija Cold Turkey; nigdy Vivaldi).
Linux (Steam Deck): osobny Chromium (flatpak) z czystym profilem, tylko do
podpisu, w trybie gry uruchamiany własnym skrótem Steam, żeby gamescope pokazał
okno. Nie Vivaldi użytkownika: przy jego kilkudziesięciu (uśpionych) kartach
connect_over_cdp wisi, bo Playwright podpina się do każdej karty (4.11.2026).

Deck, praca w tle (`open_context(w_tle=True)`: skrzynka, dowody — kroki bez
człowieka): Chromium bez okna (--headless=new, ten sam profil = ta sama sesja
e-Doręczeń) jako jednostka systemd usera `chromium-podpis-tlo`, NIE jako gra
Steam. Kazus 5.11.2026: Chromium ze skrótu Steam jest w cgroup
steam-launcher.service, więc ginie przy każdym restarcie Steama (3× w godzinę),
a `steam://rungameid` nic nie robi, gdy w Steamie działa inna „gra” (mpv).
Kroki z człowiekiem (stempel, QR, pasek „Wyślij”) dalej idą przez skrót Steam —
przed nimi instancja w tle jest zatrzymywana (jeden profil = jedna instancja).
"""
import json
import os
import re
import struct
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import zlib
from pathlib import Path

from playwright.sync_api import BrowserContext, sync_playwright

MAC = sys.platform == "darwin"
# Deck: 9223, żeby nie kolidować z Vivaldi uruchomionym z portem 9222
CDP_PORT = 9222 if MAC else 9223
CDP_URL = f"http://localhost:{CDP_PORT}"
CHROME_BIN = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

CHROMIUM_APP = "org.chromium.Chromium"
CHROMIUM_PROFIL = Path.home() / ".var/app" / CHROMIUM_APP / "config/podpis"
# Skrót Steam wskazuje ten skrypt (stałe parametry, bez podmiany flag)
CHROMIUM_SKRYPT = Path.home() / ".local/share/podpisz/chromium-podpis.sh"
# Chromium z flatpaka widzi z $HOME tylko xdg-download: tu leży PDF do wgrania
# i katalog tymczasowy Playwrighta (pobieranie podpisanego pliku).
WYMIANA = Path.home() / "Downloads" / "podpis"
TLO_UNIT = "chromium-podpis-tlo"


def open_context(headless: bool = False, activate: bool = False,
                 w_tle: bool = False) -> BrowserContext:
    """
    Uruchamia Google Chrome z --remote-debugging-port i łączy się przez CDP.
    Nie korzysta z domyślnej przeglądarki systemu (Vivaldi itp.).
    Fokus: domyślnie NIE przenosimy Chrome na wierzch — okno ma przejąć fokus
    dopiero, gdy człowiek ma coś zrobić (ocena stempla, skan QR); zob. podpis.py.
    `activate=True` przywraca stare zachowanie (np. `--login`).
    """
    if not MAC:
        tmp = WYMIANA / ".tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        os.environ["TMPDIR"] = str(tmp)
    p = sync_playwright().start()

    # Upewnij się, że na porcie siedzi GOOGLE CHROME (nie Vivaldi ani coś innego)
    if MAC and _cdp_browser_name() not in ("", "Chrome"):
        # Port zajęty przez inną przeglądarkę — zabij i uruchom Chrome na nowym porcie
        print(f"  Uwaga: na porcie {CDP_PORT} siedzi {_cdp_browser_name()}, nie Chrome.")
        print(f"  Uruchamiam Chrome na tym samym porcie…")
        subprocess.run(["pkill", "-f", f"--remote-debugging-port={CDP_PORT}"], check=False)
        time.sleep(1)

    if not MAC and not w_tle and _chrome_alive() and _tlo_aktywne():
        # krok z człowiekiem: instancja bez okna musi ustąpić skrótowi Steam
        _zatrzymaj_tlo()

    if not _chrome_alive():
        if MAC:
            _launch_chrome()
        elif w_tle:
            _launch_chromium_tlo()
        else:
            _launch_chromium()
        for _ in range(20 if MAC else 90):
            if _chrome_alive():
                break
            time.sleep(0.5)
        else:
            if not MAC:
                raise RuntimeError(
                    f"Chromium nie odpowiada na porcie CDP {CDP_PORT}."
                    + ("" if w_tle else " Czy w Steamie nie działa inna gra (np. mpv)? "
                       "Zamknij ją albo uruchom ręcznie skrót „chromium-podpis”."))

    # Chrome bez żadnej karty (wszystkie okna zamknięte, proces żyje — macOS)
    # odrzuca connect_over_cdp: „Browser.setDownloadBehavior: Browser context
    # management is not supported” (kazus 6.12.2026). Wtedy otwieramy pustą kartę.
    if not _ma_karte():
        _nowa_karta()
    try:
        browser = p.chromium.connect_over_cdp(CDP_URL)
    except Exception as e:
        if "context management is not supported" not in str(e):
            raise
        _nowa_karta()
        browser = p.chromium.connect_over_cdp(CDP_URL)
    ctx = browser.contexts[0] if browser.contexts else browser.new_context()

    if activate:
        _activate_chrome()
    return ctx


def _ma_karte() -> bool:
    """Czy przeglądarka na porcie CDP ma choć jedną kartę (target typu page)."""
    try:
        resp = urllib.request.urlopen(f"{CDP_URL}/json/list", timeout=2)
        return any(t.get("type") == "page" for t in json.loads(resp.read()))
    except Exception:
        return True  # nie wiemy — niech connect_over_cdp sam rozstrzygnie


def _nowa_karta() -> None:
    try:
        req = urllib.request.Request(f"{CDP_URL}/json/new?about:blank", method="PUT")
        urllib.request.urlopen(req, timeout=5).read()
        time.sleep(0.5)
    except Exception as e:
        print(f"  (nie udało się otworzyć pustej karty przez CDP: {e})")


def _cdp_browser_name() -> str:
    """Zwraca nazwę przeglądarki na porcie CDP ('Chrome', 'Vivaldi', '' jeśli brak)."""
    try:
        resp = urllib.request.urlopen(f"{CDP_URL}/json/version", timeout=1)
        data = json.loads(resp.read())
        browser_str = data.get("Browser", "")  # np. "Chrome/152.0.7977.42"
        name = browser_str.split("/")[0]        # "Chrome"
        return name
    except Exception:
        return ""


def _chrome_alive() -> bool:
    if not MAC:
        return _cdp_browser_name() != ""
    return _cdp_browser_name() == "Chrome"


def _gamescope() -> bool:
    """Tryb gry Steam Decka (gamescope) — okna spoza Steama są tam niewidoczne."""
    return subprocess.run(["pgrep", "-x", "gamescope|gamescope-wl"],
                          capture_output=True).returncode == 0


def _steam_appid() -> int | None:
    """appid skrótu Steam do CHROMIUM_SKRYPT z shortcuts.vdf (None = brak skrótu)."""
    for vdf in (Path.home() / ".local/share/Steam/userdata").glob("*/config/shortcuts.vdf"):
        dane = vdf.read_bytes()
        exe = f'"{CHROMIUM_SKRYPT}"'.encode()
        for m in re.finditer(rb"\x02appid\x00(.{4})\x01AppName\x00([^\x00]*)\x00\x01Exe\x00([^\x00]*)\x00",
                             dane, re.S):
            if m.group(3) == exe:
                return struct.unpack("<I", m.group(1))[0] or \
                    zlib.crc32(exe + m.group(2)) | 0x80000000
    return None


def _skrypt_chromium() -> None:
    CHROMIUM_PROFIL.mkdir(parents=True, exist_ok=True)
    CHROMIUM_PROFIL.chmod(0o700)  # profil trzyma sesję gov.pl
    CHROMIUM_SKRYPT.parent.mkdir(parents=True, exist_ok=True)
    CHROMIUM_SKRYPT.write_text(
        "#!/usr/bin/env bash\n"
        "# Chromium do podpisu (podpisz). Skrót Steam wskazuje ten plik.\n"
        f"exec flatpak run {CHROMIUM_APP} --user-data-dir={CHROMIUM_PROFIL} "
        f"--remote-debugging-address=127.0.0.1 --remote-debugging-port={CDP_PORT} --no-first-run --no-default-browser-check \"$@\"\n")
    CHROMIUM_SKRYPT.chmod(0o755)


def _launch_chromium() -> None:
    """Uruchamia Chromium do podpisu. W trybie pulpitu wprost, w trybie gry przez
    skrót Steam (dodawany przy pierwszym użyciu przez steam://addnonsteamgame)."""
    if subprocess.run(["flatpak", "info", CHROMIUM_APP], capture_output=True).returncode != 0:
        raise RuntimeError(f"Brak {CHROMIUM_APP}: flatpak install --user flathub {CHROMIUM_APP}")
    _skrypt_chromium()
    if not _gamescope():
        subprocess.Popen([str(CHROMIUM_SKRYPT)], env={"DISPLAY": ":0", **os.environ},
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        return
    appid = _steam_appid()
    if appid is None:
        # to samo co steamos-add-to-steam, bez jego bramki kmimetypefinder
        # (skrypt .sh rozpoznaje jako „Unsupported file type”)
        Path("/tmp/addnonsteamgamefile").touch()
        url = "steam://addnonsteamgame/" + urllib.parse.quote(str(CHROMIUM_SKRYPT), safe="")
        subprocess.run(["steam", url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=30, check=False)
        for _ in range(20):
            time.sleep(1)
            if (appid := _steam_appid()) is not None:
                break
        else:
            raise RuntimeError("Nie udało się dodać skrótu Chromium do Steama.")
        print(f"  Dodano skrót Steam: {CHROMIUM_SKRYPT.name} (appid {appid})")
    subprocess.run(["steam", f"steam://rungameid/{(appid << 32) | 0x02000000}"],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=20, check=False)


def _pidy_tla() -> list[str]:
    """PID-y Chromium bez okna na naszym porcie CDP. Stan jednostki TLO_UNIT nie
    wystarcza: flatpak przenosi przeglądarkę do własnego scope'u, a jednostka
    gaśnie (kazus 6.11.2026: --login trafił do instancji w tle, okna nie było)."""
    wynik = subprocess.run(["pgrep", "-af", "--", f"--remote-debugging-port={CDP_PORT}"],
                           capture_output=True, text=True).stdout
    return [l.split()[0] for l in wynik.splitlines() if "--headless" in l]


def _tlo_aktywne() -> bool:
    return (subprocess.run(["systemctl", "--user", "is-active", "--quiet", TLO_UNIT]).returncode == 0
            or bool(_pidy_tla()))


def _zatrzymaj_tlo() -> None:
    subprocess.run(["systemctl", "--user", "stop", TLO_UNIT], check=False)
    if pidy := _pidy_tla():
        subprocess.run(["kill", *pidy], check=False)
    for _ in range(30):
        if not _chrome_alive():
            break
        time.sleep(0.5)
    time.sleep(1)  # profil zwalnia blokadę chwilę po zamknięciu portu


def _launch_chromium_tlo() -> None:
    """Chromium bez okna, poza Steamem: przeżywa restarty Steama i nie zajmuje
    „gry”. UA bez „HeadlessChrome”, żeby portal widział zwykłą przeglądarkę."""
    if subprocess.run(["flatpak", "info", CHROMIUM_APP], capture_output=True).returncode != 0:
        raise RuntimeError(f"Brak {CHROMIUM_APP}: flatpak install --user flathub {CHROMIUM_APP}")
    _skrypt_chromium()
    wersja = subprocess.run(["flatpak", "run", CHROMIUM_APP, "--version"], capture_output=True,
                            text=True).stdout.split()[-1:] or ["156.0.0.0"]
    ua = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
          f"Chrome/{wersja[0]} Safari/537.36")
    subprocess.run(["systemctl", "--user", "reset-failed", TLO_UNIT], capture_output=True)
    subprocess.run(["systemd-run", "--user", "--collect", "--quiet", f"--unit={TLO_UNIT}",
                    str(CHROMIUM_SKRYPT), "--headless=new", f"--user-agent={ua}"], check=True)


def _launch_chrome() -> None:
    """Uruchamia Google Chrome z CDP i dedykowanym profilem (katalog profile/ w repo)."""
    profile = Path(__file__).resolve().parents[2] / "profile"
    profile.mkdir(exist_ok=True)
    profile.chmod(0o700)  # profil trzyma sesję gov.pl
    subprocess.Popen([
        CHROME_BIN,
        "--remote-debugging-address=127.0.0.1",
        f"--remote-debugging-port={CDP_PORT}",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
    ])


def _cdp_pid() -> int | None:
    """PID procesu Chrome, który słucha na porcie CDP (instancja podpisz)."""
    try:
        out = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{CDP_PORT}", "-sTCP:LISTEN", "-t"],
            capture_output=True, text=True, timeout=3,
        ).stdout.split()
        return int(out[0]) if out else None
    except Exception:
        return None


def _activate_chrome() -> bool:
    """Przenosi okno Chrome narzędzia podpisz na wierzch (macOS). Zwraca True, gdy się udało.

    Na Macu działa kilka niezależnych instancji Chrome (retumilo na 19222,
    podpisz na 9222). `tell application "Google Chrome" to activate` wybiera
    instancję według nazwy — mogła to być ta niewłaściwa. Celujemy więc po PID-zie
    procesu nasłuchującego na naszym porcie CDP, przez JXA + NSRunningApplication.

    NIE przez System Events (`set frontmost of process…`): `osascript` uruchomiony
    z ssh/nohup nie ma uprawnienia dostępu wspomaganego (błąd -25211), a wywołanie
    z `check=False` zawodziło CICHO — fokus nigdy nie wskakiwał (kalibracja
    22.10.2026). JXA/NSRunningApplication uprawnień nie wymaga.

    Linux: no-op — w trybie gry fokus ma aplikacja uruchomiona przez Steam."""
    if not MAC:
        return True
    pid = _cdp_pid()
    if pid:
        script = (
            "ObjC.import('AppKit');"
            f"var a=$.NSRunningApplication.runningApplicationWithProcessIdentifier({pid});"
            "a ? a.activateWithOptions($.NSApplicationActivateIgnoringOtherApps) : false"
        )
        cmd = ["osascript", "-l", "JavaScript", "-e", script]
    else:
        cmd = ["osascript", "-e", 'tell application "Google Chrome" to activate']
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=4, check=False)
        ok = r.returncode == 0 and "false" not in r.stdout.lower()
        if not ok:
            print(f"  [fokus] aktywacja Chrome nie powiodła się: {(r.stderr or r.stdout).strip()[:120]}")
        return ok
    except Exception as e:
        print(f"  [fokus] aktywacja Chrome — wyjątek: {e}")
        return False
