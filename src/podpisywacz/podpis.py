"""Automatyzacja podpisywania PDF na podpis.gov.pl (podpis zaufany, mObywatel)."""
from __future__ import annotations

import re
import subprocess
import sys
import time
from pathlib import Path

from playwright.sync_api import BrowserContext, Page

from .browser import _activate_chrome

PT2MM = 25.4 / 72.0  # punkt PDF (1/72 cala) → mm


def _pause(page: Page, seconds: float) -> None:
    """Pauza, która PRZETWARZA zdarzenia Playwrighta (w przeciwieństwie do time.sleep).

    Sync API aktualizuje `page.url`/stan karty tylko podczas wywołań Playwrighta.
    Pętla czekająca na user-a wyłącznie na `time.sleep` + `page.url` widzi więc
    zdezaktualizowany URL w nieskończoność (kazus 22.10.2026: Chrome stał na
    stronie podpisu, skrypt wciąż „czekał na Zapisz"). Każda pętla, która czeka
    na zmianę strony, MA używać tej funkcji."""
    try:
        page.wait_for_timeout(int(seconds * 1000))
    except Exception:
        time.sleep(seconds)


def _live_url(page: Page) -> str:
    """Aktualny URL odczytany z przeglądarki (round-trip), nie z cache Playwrighta."""
    try:
        return page.evaluate("() => location.href")
    except Exception:
        return page.url

def _frontmost_app() -> str:
    """Nazwa aplikacji na wierzchu (macOS) — diagnostyka fokusu przy --dump."""
    if sys.platform != "darwin":
        return "?"
    try:
        out = subprocess.run(
            ["osascript", "-e",
             'tell application "System Events" to get name of first application process whose frontmost is true'],
            capture_output=True, text=True, timeout=2,
        ).stdout.strip()
        return out or "?"
    except Exception:
        return "?"


# Aplikacja, w której pracuje człowiek (zapamiętana na starcie). Dopóki nie dojdziemy
# do kroku wymagającego człowieka (bramka stempla, QR), Chrome NIE ma prawa
# trzymać fokusu — strażnik oddaje go tej aplikacji.
_USER_APP: str | None = None


def _remember_user_app() -> None:
    global _USER_APP
    app = _frontmost_app()
    _USER_APP = None if app in ("", "?", "Google Chrome") else app


def _guard_focus(etap: str = "") -> None:
    """Jeśli Chrome zabrał fokus przed bramką — oddaj go aplikacji człowieka."""
    if not _USER_APP:
        return
    if _frontmost_app() == "Google Chrome":
        try:
            subprocess.run(["osascript", "-e", f'tell application "{_USER_APP}" to activate'],
                           timeout=3, check=False)
            print(f"  [fokus] Chrome zabrał fokus ({etap}) — oddaję: {_USER_APP}")
        except Exception:
            pass


def _new_page_background(ctx: BrowserContext) -> Page:
    """Nowa karta BEZ aktywowania okna (CDP Target.createTarget background=true).
    `ctx.new_page()` podnosi okno Chrome (kazus 22.10.2026: fokus już na pierwszej
    stronie procesu). Fallback: zwykły new_page.

    Linux (Chromium do podpisu na Decku): okno służy tylko podpisowi, więc karta
    idzie na wierzch, a puste karty z poprzednich przebiegów są zamykane — inaczej
    user musiał sam przełączać się na właściwą kartę."""
    if sys.platform != "darwin":
        puste = ("about:blank", "chrome://newtab/", "chrome://new-tab-page/")
        page = ctx.new_page()
        for stara in list(ctx.pages):
            if stara is not page and (stara.url in puste or stara.url.startswith("chrome-error:")):
                try:
                    stara.close()
                except Exception:
                    pass
        page.bring_to_front()
        return page
    try:
        sess = ctx.browser.new_browser_cdp_session()
        with ctx.expect_page(timeout=10_000) as info:
            sess.send("Target.createTarget", {"url": "about:blank", "background": True})
        return info.value
    except Exception:
        return ctx.new_page()


# Katalog zrzutów instrumentacji (ustawiany przez --dump). None = wyłączone.
_DUMP_DIR: Path | None = None
_DUMP_SEQ = 0


def _dump(page: Page, name: str) -> None:
    """Zrzuca URL + pełny HTML + full-page screenshot dla danego kroku.

    No-op gdy instrumentacja wyłączona. Nigdy nie rzuca — diagnostyka nie może
    wywrócić realnego flow.
    """
    global _DUMP_SEQ
    if _DUMP_DIR is None:
        return
    _DUMP_SEQ += 1
    stem = f"{_DUMP_SEQ:02d}-{name}"
    try:
        (_DUMP_DIR / f"{stem}.url").write_text(page.url + "\n", encoding="utf-8")
    except Exception:
        pass
    try:
        (_DUMP_DIR / f"{stem}.html").write_text(page.content(), encoding="utf-8")
    except Exception:
        pass
    try:
        page.screenshot(path=str(_DUMP_DIR / f"{stem}.png"), full_page=True)
    except Exception:
        pass
    print(f"  [dump] {stem}  ({page.url})  [na wierzchu: {_frontmost_app()}] {time.strftime('%H:%M:%S')}")

URL_START = "https://podpis.gov.pl/podpisz-dokument-elektronicznie/"

# Wymiary strony A4 w mm
A4_W_MM = 210.0
A4_H_MM = 297.0

# Środek pola podpisu w mm od lewej i góry strony
# (pole 51,9 × 25,2 mm; pionowo: między pożegnaniem a nazwiskiem)
# Poziomo: wyśrodkowane na szerokości kolumny tekstu (~25–165 mm) → ~95 mm
# Pionowo szacunkowe — zależy od długości pisma; domyślnie ~245 mm
SIGN_X_MM_DEFAULT = 95.0
SIGN_Y_MM_DEFAULT = 245.0


def _mm_to_frac(x_mm: float, y_mm: float) -> tuple[float, float]:
    """Przelicza mm na ułamek [0,1] szerokości/wysokości strony A4."""
    return x_mm / A4_W_MM, y_mm / A4_H_MM


def sign(
    pdf_path: Path,
    ctx: BrowserContext,
    sign_x_mm: float | None = None,
    sign_y_mm: float | None = None,
    preview_path: Path | None = None,
    auto_place: bool = True,
    dump_dir: Path | None = None,
    out_path: Path | None = None,
    open_result: bool = True,
    stop_after_stamp: bool = False,
    confirm_stamp: bool = True,
) -> Path | None:
    """
    Wgrywa PDF, ustawia podpis i czeka na zatwierdzenie w mObywatelu.
    Zwraca ścieżkę do pobranego podpisanego pliku.

    sign_x_mm / sign_y_mm = None → auto-wykrywanie pola podpisu z PDF.
    confirm_stamp=True (domyślnie) → po auto-ustawieniu stempla czeka aż
    użytkownik sam kliknie „Zapisz" (może wpierw poprawić pozycję), potem
    prowadzi dalej. confirm_stamp=False (--auto) → klika „Zapisz" sam.
    stop_after_stamp=True → zatrzymaj się na podglądzie zaraz po ustawieniu
    stempla (bez „Zapisz"/„Podpisz"); NIE zamyka karty, zwraca None.
    """
    global _DUMP_DIR, _DUMP_SEQ
    if dump_dir is not None:
        dump_dir.mkdir(parents=True, exist_ok=True)
        _DUMP_DIR = dump_dir
        _DUMP_SEQ = 0
        print(f"Instrumentacja: zrzuty → {dump_dir}")
    _remember_user_app()
    page = _new_page_background(ctx)
    try:
        page.goto(URL_START, wait_until="networkidle", timeout=30_000)
    except Exception:
        pass
    _guard_focus("po otwarciu karty")
    print("Wgrywam plik…")
    signed_pdf = _upload_and_sign(
        page, pdf_path, sign_x_mm, sign_y_mm, preview_path, auto_place,
        out_path=out_path, open_result=open_result,
        stop_after_stamp=stop_after_stamp, confirm_stamp=confirm_stamp,
    )
    if stop_after_stamp:
        return None  # zostaw kartę otwartą na podglądzie
    page.close()
    return signed_pdf


def resume(
    pdf_path: Path,
    ctx: BrowserContext,
    dump_dir: Path | None = None,
    out_path: Path | None = None,
    open_result: bool = True,
) -> Path:
    """`--wznow`: dołącza do JUŻ otwartej strony podpisu (/ui/wp/<sesja>/preview
    z widocznym „Podpisz"), po „Zapisz" w edytorze stempla, i dokańcza flow
    (Podpisz → mObywatel → QR → pobranie). Ratunek, gdy pierwotny przebieg padł
    albo utknął po bramce."""
    global _DUMP_DIR, _DUMP_SEQ
    if dump_dir is not None:
        dump_dir.mkdir(parents=True, exist_ok=True)
        _DUMP_DIR, _DUMP_SEQ = dump_dir, 0
    page = None
    for pg in ctx.pages:
        if re.search(r"/ui/wp/[a-z0-9]+/preview$", _live_url(pg)) and _sign_button_ready(pg):
            page = pg
    if page is None:
        raise RuntimeError(
            "Nie znalazłem karty ze stroną podpisu (…/preview z przyciskiem „Podpisz”). "
            "Uruchom normalny przebieg bez --wznow."
        )
    print(f"Wznawiam na: {_live_url(page)}")
    _close_klauzula(page)
    return _finish_from_sign_page(page, pdf_path, out_path, open_result)


def _wait_logged_in(page: Page) -> None:
    """Jeśli jesteśmy na login.gov.pl — klika mObywatel i czeka na zatwierdzenie w aplikacji."""
    try:
        page.wait_for_load_state("networkidle", timeout=15_000)
    except Exception:
        pass

    if not _is_login_page(page):
        return

    print("Strona logowania — klikam 'Zaloguj przez mObywatel'…")
    _click_mobywatel_button(page)
    print(">>> Zatwierdź logowanie w aplikacji mObywatel na telefonie <<<")

    # Czekaj aż login.gov.pl przekieruje z powrotem do serwisu
    try:
        page.wait_for_function(
            "() => !window.location.href.includes('login.gov.pl')",
            timeout=120_000,
        )
    except Exception:
        print("  (timeout — sprawdzam URL)")

    # Obsłuż stronę wyboru kontekstu na epuap (chooseContext)
    _handle_choose_context(page)

    print(f"  Zalogowany, URL: {page.url}")


def _handle_choose_context(page: Page) -> None:
    """Klika 'Dalej'/'Kontynuuj' na stronie wyboru kontekstu epuap (jeśli się pojawi)."""
    for _ in range(10):
        try:
            page.wait_for_load_state("networkidle", timeout=5_000)
        except Exception:
            pass
        url = page.url
        if "chooseContext" not in url and "epuap" not in url:
            return
        if "chooseContext" in url or "mlpz" in url:
            print(f"  Strona kontekstu epuap ({url}) — klikam Dalej…")
            for label in ["Dalej", "Kontynuuj", "Zatwierdź", "Wybierz", "Continue", "Next", "Submit"]:
                try:
                    btn = page.locator(f"button:has-text('{label}'), input[type='submit'][value*='{label}']").first
                    if btn.is_visible(timeout=1_500):
                        btn.click()
                        time.sleep(1)
                        break
                except Exception:
                    continue
            else:
                # Spróbuj kliknąć pierwszy przycisk submit
                try:
                    page.locator("button[type='submit'], input[type='submit']").first.click()
                    time.sleep(1)
                except Exception:
                    print("  ! Nie znalazłem przycisku — sprawdź ekran przeglądarki.")
                    input("Naciśnij Enter po ręcznym kliknięciu…")
                    return
        time.sleep(1)


def _click_mobywatel_button(page: Page) -> None:
    """Klika przycisk mObywatel na login.gov.pl."""
    selectors = [
        "text=mObywatel",
        "[data-testid*='mobywatel']",
        "button:has-text('mObywatel')",
        "a:has-text('mObywatel')",
        "[class*='mobywatel']",
    ]
    for sel in selectors:
        try:
            btn = page.locator(sel).first
            if btn.is_visible(timeout=2_000):
                btn.click()
                return
        except Exception:
            continue
    print("  ! Nie znalazłem przycisku mObywatel — zaloguj się ręcznie.")


def _is_login_page(page: Page) -> bool:
    return "login.gov.pl" in page.url or "logowanie" in page.url


def _upload_and_sign(
    page: Page,
    pdf_path: Path,
    sign_x_mm: float | None,
    sign_y_mm: float | None,
    preview_path: Path | None,
    auto_place: bool,
    out_path: Path | None = None,
    open_result: bool = True,
    stop_after_stamp: bool = False,
    confirm_stamp: bool = True,
) -> Path | None:
    # Krok 1: upewnij się, że jesteśmy na stronie uploadu podpis.gov.pl
    if "podpis.gov.pl" not in page.url:
        try:
            page.goto(URL_START, wait_until="networkidle", timeout=30_000)
        except Exception:
            pass
    try:
        page.wait_for_load_state("networkidle", timeout=10_000)
    except Exception:
        pass

    # Krok 2: wgraj plik — input jest ukryty (ng-hide), ale Playwright go obsługuje
    file_input = page.locator("input[type='file']").first
    file_input.set_input_files(str(pdf_path), timeout=15_000)
    print("✓ Plik wgrany.")
    _guard_focus("po uploadzie")
    time.sleep(1)
    _close_klauzula(page)
    _dump(page, "upload")

    # Krok 3: „Dalej" → strona stempla (/preview/pdf/{id}). Po uploadzie przycisk
    # bywa renderowany z opóźnieniem — czekamy na niego (poll), a jak nie przyjdzie,
    # przerywamy zamiast brnąć bez wejścia w edytor (kończyło się timeoutem #signature).
    if "/preview/pdf/" not in page.url:
        if not _click_button_wait(
            page, ["Dalej", "Kontynuuj", "Next"], label="Dalej", timeout_s=40
        ):
            raise RuntimeError(
                "Po wgraniu PDF nie pojawił się przycisk „Dalej” (40 s) — upload "
                "mógł się nie przetworzyć. Przerywam — nic nie podpisano."
            )
        _wait_idle(page)
        time.sleep(1)
        _close_klauzula(page)

    # Krok 4: upewnij się, że jesteśmy na edytorze pozycji stempla.
    # Zwykle „Dalej" prowadzi wprost na /preview/pdf/. Gdyby jednak wylądować
    # na stronie podpisu (/preview bez /pdf/), otwórz edytor „Pokaż podgląd".
    if "/preview/pdf/" not in page.url:
        _click_button_wait(
            page, ["Pokaż podgląd dokumentu", "Pokaż podgląd"],
            label="Pokaż podgląd", timeout_s=20,
        )
        try:
            page.wait_for_url("**/preview/pdf/**", timeout=15_000)
        except Exception:
            pass
        _wait_idle(page)
    _close_klauzula(page)
    _dump(page, "stamp-page")

    # Strażnik: musimy być w edytorze stempla. Jeśli nie — przerywamy jasno,
    # zamiast czekać 30 s na nieistniejący #signature i wywalać się tracebackiem.
    if not _editor_present(page):
        raise RuntimeError(
            "Nie wszedłem w edytor pozycji stempla (URL: "
            f"{page.url}). Strona po wgraniu wyglądała inaczej niż zwykle. "
            "Przerywam — nic nie podpisano."
        )

    # Krok 5: ustaw stempel (auto-drag albo ręcznie przez dialog)
    # Auto-pozycja: gdy nie podano --x/--y, wykryj pole podpisu z PDF wraz ze
    # STRONĄ (dla pism wielostronicowych podpis jest na ostatniej). Edytor jest
    # paginowany — `_place_stamp` nawiguje na właściwą stronę i tam ustawia stempel.
    target_page = 1
    if auto_place and (sign_x_mm is None or sign_y_mm is None):
        det = _detect_signature_field(pdf_path)
        if det:
            sign_x_mm, sign_y_mm, target_page, total_pages = det
            print(
                f"  Pole podpisu wykryte z PDF: ({sign_x_mm:.0f} mm, {sign_y_mm:.0f} mm), "
                f"strona {target_page}/{total_pages}"
            )
        else:
            print("  (auto-pozycja: nie wykryto kotwicy — używam domyślnej pozycji)")
    if sign_x_mm is None:
        sign_x_mm = SIGN_X_MM_DEFAULT
    if sign_y_mm is None:
        sign_y_mm = SIGN_Y_MM_DEFAULT
    _place_stamp(page, sign_x_mm, sign_y_mm, auto_place, target_page=target_page)
    _guard_focus("po ustawieniu stempla")
    _dump(page, "stamp-placed")

    if stop_after_stamp:
        _close_klauzula(page)  # czysty widok do oceny
        print("\n⏸  STOP na podglądzie — stempel ustawiony, NIE podpisuję.")
        print("   Oceń pozycję w oknie Chrome. Karta zostaje otwarta.")
        return None

    # Krok 6: przejście na stronę podpisu (/preview, bez /pdf/). ŻADNEGO go_back.
    _close_klauzula(page)
    if confirm_stamp:
        # BRAMKA POTWIERDZENIA: user ogląda auto-pozycję, ew. sam przesuwa stempel,
        # i sam klika „Zapisz". Zamiast wykrywać samo „zejście z /preview/pdf"
        # (co race'owało, gdy user wracał do edytora), czekamy na STAN DOCELOWY:
        # widoczny przycisk „Podpisz" na stronie podpisu. Odporne na to, że user
        # w międzyczasie skacze między edytorem a stroną podpisu.
        # Fokus dopiero TU — człowiek ma ocenić pozycję stempla w oknie Chrome.
        # Wcześniej (upload, „Dalej", auto-drag) przeglądarka pracuje w tle.
        global _USER_APP
        _USER_APP = None  # od teraz Chrome ma fokus — człowiek działa w oknie
        _activate_chrome()
        try:
            page.bring_to_front()
        except Exception:
            pass
        print(f"  [fokus] aktywacja Chrome (bramka) {time.strftime('%H:%M:%S')}")
        print("\n⏸  Stempel ustawiony automatycznie. Sprawdź/popraw pozycję w Chrome,")
        print("   a gdy będzie OK — kliknij „Zapisz” i NIE ruszaj już przeglądarki.")
        print("   Czekam aż pojawi się strona podpisu… (do 30 min)")
        if not _wait_for_sign_page(page, timeout_s=1800):
            # Bramka wygasła bez „Zapisz" — NIE lecimy dalej (inaczej klikalibyśmy
            # w próżnię i dobili do timeoutu QR). Czysty stop.
            raise RuntimeError(
                "Nie doszedłem na stronę podpisu — albo nie kliknąłeś „Zapisz” "
                "w oknie Chrome (czekałem do 30 min), albo edytor stempla się nie "
                "ustawił. Przerywam — nic nie podpisano."
            )
    else:
        # tryb --auto: klikamy „Zapisz" sami, potem czekamy na stronę podpisu
        _click_button(page, ["Zapisz", "Save", "Zatwierdź"], label="Zapisz")
        _wait_for_sign_page(page, timeout_s=30, must_leave_editor=False)
    _wait_idle(page)
    _close_klauzula(page)
    return _finish_from_sign_page(page, pdf_path, out_path, open_result)


def _finish_from_sign_page(
    page: Page, pdf_path: Path, out_path: Path | None, open_result: bool
) -> Path:
    """Kroki 7–10: od strony podpisu (/preview, widoczny „Podpisz") do pobrania
    podpisanego pliku. Wydzielone, żeby `--wznow` mogło dołączyć do już otwartej
    strony podpisu, gdy pierwotny przebieg padł po „Zapisz"."""
    _dump(page, "sign-page")

    # Krok 7: „Podpisz" → strona wyboru metody podpisu (/signature/select)
    if not _click_button(page, ["Podpisz", "Zatwierdź i podpisz", "Sign"], label="Podpisz"):
        print("  ! Nie znalazłem przycisku 'Podpisz' — sprawdź ekran przeglądarki.")
    try:
        page.wait_for_load_state("networkidle", timeout=15_000)
    except Exception:
        pass
    print(f"  URL po Podpisz: {page.url}")
    _dump(page, "after-podpisz")

    # Krok 8: wybór metody „Aplikacja mObywatel" → ekran z kodem QR
    _choose_mobywatel(page)
    _dump(page, "mobywatel-qr")

    # Krok 9: użytkownik skanuje QR z ekranu Chrome i zatwierdza w aplikacji.
    # Drugi i ostatni moment, w którym okno ma przejąć fokus.
    _activate_chrome()
    try:
        page.bring_to_front()
    except Exception:
        pass
    print("\n>>> ZESKANUJ kod QR w oknie Chrome aplikacją mObywatel,")
    print("    potem w aplikacji wybierz „Udostępnij dane”. (czekam do 6 minut)")
    if not _wait_for_mobywatel(page, timeout_s=360):
        raise RuntimeError(
            "Nie wykryto strony podsumowania po zatwierdzeniu — sprawdź okno Chrome "
            "i zrzuty w katalogu --dump."
        )

    # Krok 10: pobierz podpisany plik (i otwórz do akceptacji)
    return _download_signed(page, pdf_path, out_path=out_path, open_result=open_result)


def _choose_mobywatel(page: Page) -> None:
    """Na stronie wyboru metody podpisu (podpis.gov.pl `/signature/select`,
    ew. login.gov.pl) klika kafel „Aplikacja mObywatel" — bezhasłowa ścieżka
    z kodem QR. Czeka aż pojawi się ekran mObywatela (login.mobywatel.gov.pl).
    NIE wybieramy „Profil zaufany" (prowadzi do logowania hasłem na pz.gov.pl)."""
    # Kafel „Aplikacja mObywatel" bywa <button>, <a> albo elementem z aria-label
    # (NIE zawsze <button>) — dlatego próbujemy szeregu selektorów, nie tylko
    # button:has-text. Jawnie WYKLUCZAMY linki do sklepów ze stopki („Pobierz
    # aplikację mObywatel z Google Play/App Store": target=_blank, klasy
    # google-play-link/app-store-link), które też zawierają słowo „mObywatel".
    sklepy = ":not([target='_blank']):not(.google-play-link):not(.app-store-link)"
    selektory = [
        f"button:has-text('Aplikacja mObywatel'), a{sklepy}:has-text('Aplikacja mObywatel')",
        "button:has-text('Podpisz aplikacją mObywatel'), a:has-text('Podpisz aplikacją mObywatel')",
        "[aria-label*='Aplikacja mObywatel'], [aria-label*='podpisem mObywatel']",
        f"button:has-text('mObywatel'), a{sklepy}:has-text('mObywatel')",
    ]

    # poczekaj aż wczyta się strona wyboru metody po „Podpisz" i klik kafla
    deadline = time.time() + 25
    while time.time() < deadline:
        if "mobywatel" in page.url:
            print(f"  Ekran mObywatel: {page.url}")
            return  # już na ekranie QR
        _close_klauzula(page)
        for sel in selektory:
            try:
                el = page.locator(sel).first
                if el.is_visible(timeout=600):
                    el.click()
                    print(f"  Kliknięto kafel mObywatel przez: {sel}")
                    try:
                        page.wait_for_url("**mobywatel.gov.pl**", timeout=15_000)
                    except Exception:
                        pass
                    _wait_idle(page, timeout=8_000)
                    if "mobywatel" in page.url:
                        print(f"  Ekran mObywatel: {page.url}")
                        return
            except Exception:
                continue
        _wait_idle(page, timeout=2_000)
        time.sleep(1)

    print("  ! Nie kliknąłem kafla „Aplikacja mObywatel” — sprawdź ekran przeglądarki.")
    # Diagnostyka: wypisz widoczne klikalne elementy, żeby dobrać selektor.
    try:
        opcje = page.evaluate(
            "() => Array.from(document.querySelectorAll('button, a, [role=button]'))"
            ".filter(e => e.offsetParent !== null)"
            ".map(e => ((e.innerText||'').trim() + ' | aria=' + (e.getAttribute('aria-label')||'')))"
            ".filter(t => t.length > 3).slice(0, 40)"
        )
        print("  Widoczne opcje na ekranie:")
        for o in opcje:
            print(f"    · {o}")
    except Exception:
        pass


def _wait_idle(page: Page, timeout: int = 10_000) -> None:
    try:
        page.wait_for_load_state("networkidle", timeout=timeout)
    except Exception:
        pass


def _editor_present(page: Page) -> bool:
    """Czy jesteśmy w edytorze pozycji stempla (URL /preview/pdf/ albo widoczny
    dragowalny `#signature`)."""
    try:
        if "/preview/pdf/" in _live_url(page):
            return True
    except Exception:
        pass
    try:
        return page.locator("#signature").count() > 0
    except Exception:
        return False


def _sign_button_ready(page: Page) -> bool:
    try:
        return page.locator("button:has-text('Podpisz')").first.is_visible(timeout=400)
    except Exception:
        return False


def _wait_for_sign_page(
    page: Page, timeout_s: int = 600, must_leave_editor: bool = True
) -> bool:
    """Czeka na stronę podpisu (widoczny „Podpisz", brak edytora stempla).

    Wykrywa KRAWĘDŹ „edytor → strona podpisu", nie sam fakt bycia poza edytorem.
    Na dokumentach 1-stronicowych po „Dalej" można wylądować od razu na stronie
    podpisu (z widocznym „Podpisz"): przy detekcji samego poziomu bramka odpalała
    się natychmiast, zanim użytkownik obejrzał i zapisał pozycję stempla („sam
    leci dalej"). Dlatego najpierw MUSIMY zobaczyć edytor, a dopiero potem jego
    zniknięcie. Jeśli edytor się nie pojawi (stempel się nie ustawił) — zwracamy
    False zamiast po cichu prowadzić do podpisu. Nie blokuje na `input()` (działa
    zdalnie). Zwraca True po dojściu na stronę podpisu, False po czasie."""
    deadline = time.time() + timeout_s
    grace = time.time() + 20  # ile czekać, aż edytor w ogóle się pokaże
    seen_editor = False
    last_beat = time.time()
    while time.time() < deadline:
        try:
            if page.is_closed():
                print("  ! Karta Chrome została zamknięta — przerywam (nic nie podpisano).")
                return False
        except Exception:
            pass
        in_editor = _editor_present(page)
        if in_editor:
            seen_editor = True
        elif _sign_button_ready(page):
            if seen_editor or not must_leave_editor:
                print("  ✓ Strona podpisu gotowa (Podpisz) — prowadzę dalej.")
                return True
            if time.time() > grace:
                # Nigdy nie zobaczyliśmy edytora, a jesteśmy na stronie podpisu:
                # stempel nie został ustawiony. NIE lecimy dalej w próżnię.
                print("  ! Nie wykryłem edytora stempla — pozycja mogła się nie ustawić.")
                return False
        if time.time() - last_beat > 30:
            print(f"  … czekam (edytor={in_editor}, URL …{_live_url(page)[-40:]})")
            last_beat = time.time()
        _pause(page, 1.0)
    return False


def _place_stamp(
    page: Page, x_mm: float, y_mm: float, auto_place: bool, target_page: int = 1
) -> None:
    """Ustawia dragowalny stempel `#signature` na stronie `target_page`.
    auto_place=True → programowy drag; inaczej natywny dialog i ręczny drag."""
    stamp = page.locator("#signature")
    try:
        stamp.wait_for(state="visible", timeout=10_000)
    except Exception:
        print("  ! Nie znalazłem stempla #signature — może canvas się nie doładował.")

    if not auto_place:
        try:
            page.evaluate("window.scrollTo(0, 0)")
        except Exception:
            pass
        print("PODGLĄD otwarty w Chrome — przeciągnij stempel, potem kliknij OK.")
        _macos_dialog("Ustaw stempel podpisu w Chrome,\npotem kliknij OK tutaj.", title="podpisz")
        return

    _auto_drag_stamp(page, x_mm, y_mm, target_page=target_page)


def _goto_editor_page(page: Page, target_page: int) -> None:
    """W paginowanym edytorze (ng2-pdf-viewer) przechodzi na `target_page`.
    Preferuje pole „Aktualna strona X z N"; fallback „ostatnia strona"."""
    if target_page <= 1:
        return
    try:
        inp = page.locator("input[aria-label^='Aktualna strona']").first
        if inp.is_visible(timeout=2_000):
            inp.fill(str(target_page))
            inp.press("Enter")
            time.sleep(1.2)
            print(f"  Edytor → strona {target_page}")
            return
    except Exception:
        pass
    try:
        btn = page.locator("button[aria-label*='ostatniej strony']").first
        if btn.is_visible(timeout=2_000):
            btn.click()
            time.sleep(1.2)
            print("  Edytor → ostatnia strona (fallback)")
    except Exception:
        pass


def _current_canvas_rect(page: Page) -> dict | None:
    """Przewija realny canvas AKTUALNEJ strony w pełni do widoku i zwraca jego
    prostokąt w układzie viewportu (getBoundingClientRect). Kluczowe dla pism
    wielostronicowych: bez scrollIntoView stempel bywa poza ekranem i drag
    liczy złe współrzędne."""
    try:
        page.evaluate(
            "() => { const cs=[...document.querySelectorAll('canvas')]"
            ".filter(c=>c.width>50); const c=cs[cs.length-1];"
            " if(c) c.scrollIntoView({block:'start'}); }"
        )
        time.sleep(0.8)
        return page.evaluate(
            "() => { const cs=[...document.querySelectorAll('canvas')]"
            ".filter(c=>c.width>50); const c=cs[cs.length-1]; if(!c) return null;"
            " const r=c.getBoundingClientRect();"
            " return {x:r.x, y:r.y, w:r.width, h:r.height}; }"
        )
    except Exception:
        return None


def _auto_drag_stamp(page: Page, x_mm: float, y_mm: float, target_page: int = 1) -> None:
    """Przeciąga `#signature` tak, by jego środek trafił w (x_mm, y_mm) liczone
    od lewego górnego rogu strony `target_page`. Edytor jest paginowany
    (ng2-pdf-viewer): najpierw nawigujemy na właściwą stronę, przewijamy jej
    canvas w pełni do widoku, potem mapujemy współrzędne na jego prostokąt.
    CDK reaguje na zdarzenia myszy — ustawienie `transform` przez JS nie
    zaktualizowałoby modelu i „Zapisz" by go nie zachował."""
    _goto_editor_page(page, target_page)
    _close_banners(page)
    rect = _current_canvas_rect(page)
    stamp = page.locator("#signature").first
    sb = stamp.bounding_box()
    if not rect or not sb:
        print("  ! Brak wymiarów strony/stempla — pomijam auto-drag (przesuń ręcznie).")
        return

    hw, hh = sb["width"] / 2, sb["height"] / 2
    # KLUCZOWE (odkrycie 18.09.2026, Chrome 152): start dragu w środku stempla
    # (50% wysokości) nie działa — IMG child stempla (~Y=12-92px w rect 104px)
    # przechwytuje hit-test i CDK nie odpala drag. Test wykazał że DRAG DZIAŁA
    # od ~70% wysokości w dół. Używamy 75% jako bezpiecznej wartości.
    grip_offset_y = sb["height"] * 0.75

    # Niski ekran (Steam Deck: viewport ~693 px przy stronie ~1100 px): pole
    # podpisu leży poza widokiem, a mysz nie wyjedzie poza viewport — drag
    # utykał 252 px od celu (4.11.2026). Dlatego przeciągamy płynnymi gestami
    # (jeden gest = jedno wciśnięcie, ruch co ~15 px), a gdy cel jest poza
    # ekranem — do krawędzi widoku, przewijamy i kończymy drugim gestem.
    # Ustawienie `transform` przez JS nie wchodzi w grę (model CDK, zob. wyżej).
    def _cel() -> tuple[float, float] | None:
        r = page.evaluate(
            "() => { const cs=[...document.querySelectorAll('canvas')]"
            ".filter(c=>c.width>50); const c=cs[cs.length-1]; if(!c) return null;"
            " const r=c.getBoundingClientRect(); return {x:r.x, y:r.y, w:r.width, h:r.height}; }")
        if not r:
            return None
        cx = r["x"] + (x_mm / A4_W_MM) * r["w"]
        cy = r["y"] + (y_mm / A4_H_MM) * r["h"]
        return (min(max(cx, r["x"] + hw), r["x"] + r["w"] - hw),
                min(max(cy, r["y"] + hh), r["y"] + r["h"] - hh))

    vh = page.evaluate("() => innerHeight")
    margines = hh + 10
    for _gest in range(4):
        cel, cur = _cel(), stamp.bounding_box()
        if not cel or not cur:
            break
        if cur["y"] < 0 or cur["y"] + cur["height"] > vh:
            page.evaluate(f"window.scrollBy(0, {cur['y'] + hh - vh / 2})")
            time.sleep(0.4)
            continue
        sx, sy = cur["x"] + hw, cur["y"] + grip_offset_y
        tx = cel[0]
        ty = cel[1] - hh + grip_offset_y  # chwyt jest niżej niż środek
        ty_widok = min(max(ty, margines), vh - margines)
        dist = ((tx - sx) ** 2 + (ty - sy) ** 2) ** 0.5
        if dist < 8:
            break
        page.mouse.move(sx, sy)
        time.sleep(0.1)
        page.mouse.down()
        time.sleep(0.1)
        page.mouse.move(tx, ty_widok,
                        steps=max(5, int(((tx - sx) ** 2 + (ty_widok - sy) ** 2) ** 0.5 / 15)))
        page.mouse.up()
        time.sleep(0.3)
        if ty_widok != ty:  # cel poza ekranem: przewiń, by stempel był na środku
            page.evaluate(f"window.scrollBy(0, {ty_widok - vh / 2})")
            time.sleep(0.4)
    final = stamp.bounding_box() or {}
    cel = _cel() or (0, 0)
    err = ((final.get("x", 0) + hw - cel[0]) ** 2 + (final.get("y", 0) + hh - cel[1]) ** 2) ** 0.5
    if err <= 40:
        print(f"✓ Stempel przeciągnięty do ({x_mm:.0f} mm, {y_mm:.0f} mm), strona {target_page}.")
        time.sleep(0.5)
        return
    print(f"  Płynny drag chybił o {err:.0f}px — dociągam mini-krokami.")
    rect = _current_canvas_rect(page) or rect
    target_cx = rect["x"] + (x_mm / A4_W_MM) * rect["w"]
    target_cy = rect["y"] + (y_mm / A4_H_MM) * rect["h"]
    target_cx = min(max(target_cx, rect["x"] + hw), rect["x"] + rect["w"] - hw)
    target_cy = min(max(target_cy, rect["y"] + hh), rect["y"] + rect["h"] - hh)

    # ITERACYJNY DRAG W MINI-KROKACH: kluczowa naprawa (18.09.2026, Chrome 152).
    # Chrome 152 wprowadził change w pointer event dispatch — jeśli mysz w trakcie
    # dragu opuszcza obszar `#signature`, pointermove events lądują na elemencie
    # pod nią (textLayer PDF, boundary), NIE na stemplu. CDK traci drag i zostawia
    # transform bez zmiany. Rozwiązanie: przesuwaj stempel po ~80px (mniej niż jego
    # wysokość ~104px), z pauzą między mini-dragami. Po każdym mini-dragu odczytuj
    # nowy bounding_box — stempel się przesunął, więc następny drag zaczyna z nowej
    # pozycji. Reprodukowalne odkrycie: krótki drag 100px zawsze działa;
    # długi drag jednorazowo (500px) nie ruszał stempla.
    max_step_px = 80.0
    for cycle in range(30):  # zabezpieczenie: max 30 cykli (2400px max drag)
        cur = stamp.bounding_box()
        if not cur:
            break
        cur_cx = cur["x"] + hw
        cur_cy = cur["y"] + grip_offset_y  # NIE środek — hit-test w środku (50%) leci na IMG child
        dx = target_cx - cur_cx
        dy = target_cy - cur_cy
        dist = (dx * dx + dy * dy) ** 0.5
        if dist < 8:
            break
        if dist > max_step_px:
            step_dx = dx * max_step_px / dist
            step_dy = dy * max_step_px / dist
        else:
            step_dx, step_dy = dx, dy
        page.mouse.move(cur_cx, cur_cy)
        time.sleep(0.1)
        page.mouse.down()
        time.sleep(0.1)
        micro = 5  # jak sprawdzone: 5 kroków po ~16px dla 80px = 100% skuteczność
        for i in range(1, micro + 1):
            page.mouse.move(cur_cx + step_dx * i / micro,
                            cur_cy + step_dy * i / micro)
            time.sleep(0.05)
        page.mouse.up()
        time.sleep(0.3)
    # Weryfikacja końcowa
    final = stamp.bounding_box() or {}
    fcx = final.get("x", 0) + hw
    fcy = final.get("y", 0) + hh
    err = ((fcx - target_cx) ** 2 + (fcy - target_cy) ** 2) ** 0.5
    if err > 40:
        print(f"  ⚠ Stempel odchylenie od celu: {err:.0f}px "
              f"(cel {target_cx:.0f},{target_cy:.0f}; aktualnie {fcx:.0f},{fcy:.0f})")
    print(f"✓ Stempel auto-przeciągnięty do ({x_mm:.0f} mm, {y_mm:.0f} mm), strona {target_page}.")
    time.sleep(0.5)


def _detect_signature_field(pdf_path: Path) -> tuple[float, float, int, int] | None:
    """Wykrywa środek pola podpisu w PDF przez kotwicę
    „/dokument podpisany elektronicznie/" (generator pism zwykle ją wstawia gdy
    `podpis-elektroniczny: true`). Zwraca (x_mm, y_mm, strona_1based,
    liczba_stron) — współrzędne od lewego górnego rogu tej strony (ostatnia
    z kotwicą; podpis pism wielostronicowych jest na końcu). None gdy brak
    kotwicy/pdftotext.

    Zarezerwowane pole (25,2 mm) leży NAD nazwiskiem, a formuła pod nim, więc
    środek pola ≈ górna krawędź formuły − ~18 mm."""
    try:
        out = subprocess.run(
            ["pdftotext", "-bbox", str(pdf_path), "-"],
            capture_output=True, text=True, timeout=20,
        ).stdout
    except Exception as e:
        print(f"  (auto-pozycja: pdftotext nie zadziałał: {e})")
        return None

    word_re = re.compile(
        r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">([^<]*)</word>'
    )
    page_re = re.compile(r'<page width="([\d.]+)" height="([\d.]+)">')

    pages: list[list[tuple]] = []
    cur: list[tuple] | None = None
    for line in out.splitlines():
        pm = page_re.search(line)
        if pm:
            cur = []
            pages.append(cur)
            continue
        wm = word_re.search(line)
        if wm and cur is not None:
            xmin, ymin, xmax, ymax = (float(wm.group(i)) for i in range(1, 5))
            cur.append((wm.group(5), xmin, ymin, xmax, ymax))

    # od ostatniej strony: znajdź „elektronicznie" obok „podpisany" (formuła)
    total = len(pages)
    for pi in range(total - 1, -1, -1):
        words = pages[pi]
        elektr = [w for w in words if "elektronicznie" in w[0].lower()]
        for (_t, exmin, eymin, exmax, eymax) in elektr:
            podp = [w for w in words if "podpisany" in w[0].lower() and abs(w[2] - eymin) < 6]
            if not podp:
                continue
            fx_min = min(exmin, podp[0][1])
            fx_max = max(exmax, podp[0][3])
            fy_top = min(eymin, podp[0][2])
            x_mm = ((fx_min + fx_max) / 2.0) * PT2MM
            # środek stempla w pustym polu MIĘDZY pożegnaniem a nazwiskiem;
            # 23 mm nad górną krawędzią formuły (stempel ~26,5 mm wysoki, więc
            # nieco wyżej niż geometryczny środek, by dolna krawędź nie nachodziła
            # na nazwisko — dostrojone wizualnie)
            y_mm = (fy_top * PT2MM) - 16.0  # było 23; przy 23mm stempel nachodził na "Z poważaniem" (18.09.2026)
            return (x_mm, max(y_mm, 0.0), pi + 1, total)
    return None


def _close_klauzula(page: Page) -> bool:
    """Zamyka baner „Klauzula przetwarzania danych osobowych…" (Angular
    `wds-button`). Pojawia się na wielu podstronach i potrafi przechwytywać
    kliknięcia. Zwraca True, gdy coś zamknięto."""
    selectors = [
        "aside[aria-describedby~='banner-title'] button:has-text('Zamknij')",
        "aside button:has-text('Zamknij')",
        "button:has-text('Zamknij')",
    ]
    for sel in selectors:
        try:
            btn = page.locator(sel).first
            if btn.is_visible(timeout=1_200):
                btn.click()
                time.sleep(0.3)
                return True
        except Exception:
            continue
    return False


def _close_banners(page: Page) -> None:
    """Przed ustawianiem stempla: zamyka okienko cookie (`app-cookie-banner-popup`
    dorysowuje się chwilę po załadowaniu edytora i zasłania dół strony) oraz
    baner klauzuli RODO. Czeka do ~3 s, aż okienko się pojawi."""
    for _ in range(6):
        try:
            btn = page.locator("app-cookie-banner-popup button").first
            if btn.is_visible(timeout=500):
                for etykieta in ("Zamknij", "Akceptuj", "Rozumiem", "OK"):
                    b = page.locator(f"app-cookie-banner-popup button:has-text('{etykieta}')").first
                    if b.is_visible(timeout=200):
                        btn = b
                        break
                btn.click()
                time.sleep(0.4)
                print("  Zamknięto okienko cookie.")
                break
        except Exception:
            pass
        time.sleep(0.5)  # is_visible nie czeka mimo timeout
    _close_klauzula(page)


def _macos_dialog(message: str, title: str = "podpisz") -> None:
    """Wyświetla natywny dialog macOS i czeka na kliknięcie OK."""
    import subprocess
    if sys.platform != "darwin":
        print(f"  [{title}] {message}")
        return
    safe = message.replace('"', '\\"')
    subprocess.run(
        ["osascript", "-e", f'display dialog "{safe}" buttons {{"OK"}} default button "OK" with title "{title}"'],
        timeout=300,
    )


def _dismiss_rodo(page: Page) -> None:
    """Zamyka popup RODO/cookies na podpis.gov.pl."""
    for label in ["Zamknij", "Akceptuj", "OK", "Rozumiem"]:
        try:
            btn = page.locator(f"button:has-text('{label}')").first
            if btn.is_visible(timeout=1_500):
                btn.click()
                time.sleep(0.3)
                return
        except Exception:
            continue


def _click_button(page: Page, labels: list[str], label: str = "") -> bool:
    """Klika pierwszy widoczny przycisk z listy etykiet. Zwraca True gdy kliknął."""
    for lbl in labels:
        try:
            btn = page.locator(f"button:has-text('{lbl}')").first
            if btn.is_visible(timeout=2_000):
                btn.click()
                print(f"  Kliknięto '{lbl}'")
                return True
        except Exception:
            continue
    print(f"  ! Nie znalazłem przycisku {label or labels}")
    return False


def _click_button_wait(
    page: Page, labels: list[str], label: str = "", timeout_s: int = 30
) -> bool:
    """Jak `_click_button`, ale POLLUJE aż przycisk się pojawi (do timeout_s).
    Po wgraniu PDF „Dalej" bywa renderowany z opóźnieniem — pojedynczy `is_visible`
    z krótkim timeoutem trafiał w próżnię i cały przepływ się rozjeżdżał."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        for lbl in labels:
            try:
                btn = page.locator(f"button:has-text('{lbl}')").first
                if btn.is_visible(timeout=500):
                    btn.click()
                    print(f"  Kliknięto '{lbl}'")
                    return True
            except Exception:
                continue
        time.sleep(0.8)
    print(f"  ! Nie doczekałem przycisku {label or labels} ({timeout_s}s)")
    return False


def _click_sign_type_button(page: Page) -> None:
    """Klika przycisk wyboru 'Podpisz podpisem zaufanym' na stronie podpis.gov.pl."""
    for label in ["Podpisz podpisem zaufanym", "Podpis zaufany", "Profil Zaufany", "mObywatel", "Podpisz"]:
        try:
            btn = page.locator(f"button:has-text('{label}'), a:has-text('{label}')").first
            if btn.is_visible(timeout=2_000):
                btn.click()
                time.sleep(1)
                return
        except Exception:
            continue
    # Fallback: kliknij pierwszy przycisk „Dalej" lub „Podpisz"
    for label in ["Dalej", "Kontynuuj", "Next"]:
        try:
            btn = page.locator(f"button:has-text('{label}')").first
            if btn.is_visible(timeout=1_500):
                btn.click()
                return
        except Exception:
            continue
    print("  ! Nie znalazłem przycisku wyboru podpisu — kontynuuję.")


def _confirm_settings(page: Page) -> None:
    """Przechodzi przez ekran wyboru formatu/ustawień klikając dalej/kontynuuj."""
    for btn_text in ["Dalej", "Kontynuuj", "Następny", "Continue", "Next"]:
        btn = page.locator(f"button:has-text('{btn_text}')").first
        if btn.is_visible(timeout=2_000):
            btn.click()
            page.wait_for_load_state("networkidle")
            return


def _place_signature(page: Page, sign_x_mm: float, sign_y_mm: float) -> None:
    """
    Klika w canvas/viewer podglądu PDF w miejscu odpowiadającym pozycji
    pola podpisu. Przelicza mm → px przez rozmiar renderowanej strony.
    """
    # Znajdź element renderujący stronę PDF (canvas lub div z klasą page)
    page_el = (
        page.locator("canvas").first
        if page.locator("canvas").count() > 0
        else page.locator(".page, [class*='page']").first
    )

    try:
        page_el.wait_for(timeout=8_000)
    except Exception:
        print("  ! Nie znalazłem canvasu PDF — kliknij ręcznie i naciśnij Enter.")
        input()
        return

    box = page_el.bounding_box()
    if not box:
        print("  ! Nie mogę odczytać pozycji canvasu — kliknij ręcznie i naciśnij Enter.")
        input()
        return

    frac_x, frac_y = _mm_to_frac(sign_x_mm, sign_y_mm)
    click_x = box["x"] + frac_x * box["width"]
    click_y = box["y"] + frac_y * box["height"]

    page.mouse.click(click_x, click_y)
    print(f"✓ Stempel umieszczony ({sign_x_mm} mm, {sign_y_mm} mm od lewego górnego rogu strony).")


def _interactive_place(page: Page, default_x: float, default_y: float) -> None:
    """Pyta użytkownika o współrzędne lub używa domyślnych."""
    print(f"\nDomyślna pozycja pola podpisu: x={default_x} mm, y={default_y} mm od lewego górnego rogu A4.")
    ans = input("Naciśnij Enter żeby użyć domyślnej, albo wpisz 'x,y' w mm: ").strip()
    if ans:
        try:
            x, y = (float(v) for v in ans.split(","))
        except ValueError:
            print("  Nie rozumiem — używam domyślnej pozycji.")
            x, y = default_x, default_y
    else:
        x, y = default_x, default_y
    _place_signature(page, x, y)


def _click_sign_button(page: Page) -> None:
    for label in ["Podpisz", "Zatwierdź i podpisz", "Sign", "Confirm"]:
        btn = page.locator(f"button:has-text('{label}')").first
        if btn.is_visible(timeout=2_000):
            btn.click()
            return
    # fallback: szukaj po atrybucie type=submit
    page.locator("button[type='submit']").first.click()


def _wait_for_mobywatel(page: Page, timeout_s: int = 180) -> bool:
    """Czeka aż po zatwierdzeniu w mObywatelu pojawi się strona podsumowania
    z przyciskiem „Pobierz". Zwraca True gdy wykryto podsumowanie. Nie blokuje
    na `input()` — działa też w zdalnym/zminimalizowanym terminalu."""
    deadline = time.time() + timeout_s
    last_dump = 0.0
    while time.time() < deadline:
        url = _live_url(page)
        # 1) wróciliśmy z login.gov.pl na podpis.gov.pl i jest przycisk pobrania
        if "podpis.gov.pl" in url:
            try:
                dl = page.locator(
                    "button:has-text('Pobierz'), a:has-text('Pobierz'), a[download]"
                ).first
                if dl.is_visible(timeout=800):
                    _dump(page, "summary")
                    return True
            except Exception:
                pass
        # 2) URL wprost wskazuje wynik
        if any(k in url for k in ["success", "download", "result", "wynik", "podsumowanie"]):
            _dump(page, "summary-url")
            return True
        if _DUMP_DIR is not None and time.time() - last_dump > 10:
            _dump(page, "waiting")
            last_dump = time.time()
        _pause(page, 2)
    _dump(page, "timeout")
    print("\n! Timeout — podpis mógł nie zostać zatwierdzony w czasie, albo strona")
    print("  podsumowania wygląda inaczej niż wzorzec. Sprawdź okno Chrome.")
    return False


def _find_download_button(page: Page, selectors: list[str], timeout_s: float = 25):
    """Czeka (z przetwarzaniem zdarzeń), aż któryś selektor da widoczny przycisk."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if loc.is_visible():
                    return sel, loc
            except Exception:
                continue
        _pause(page, 0.3)
    return None, None


def _download_signed(
    page: Page,
    original_pdf: Path,
    out_path: Path | None = None,
    open_result: bool = True,
) -> Path:
    """Pobiera podpisany plik ze strony „Podpisane dokumenty".

    Priorytet: przycisk pobrania POJEDYNCZEGO pliku (ikonka ⤓,
    `aria-label="Pobierz plik <nazwa>"`) — daje czysty PDF. Zbiorczy przycisk
    „Pobierz podpisane dokumenty" pakuje ZIP i bywa, że nie wyzwala eventu
    download w oczekiwanym czasie."""
    # Nazwa docelowa: <stem>_podpisany.pdf (gwarancja rozszerzenia .pdf)
    if out_path is None:
        out_path = original_pdf.with_name(original_pdf.stem + "_podpisany.pdf")
    else:
        out_path = Path(out_path)
        if out_path.suffix.lower() != ".pdf":
            out_path = out_path.with_suffix(".pdf")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    selectors = [
        "button[aria-label^='Pobierz plik'], a[aria-label^='Pobierz plik']",
        "a[download]",
        "button:has-text('Pobierz podpisane dokumenty')",
        "button:has-text('Pobierz'), a:has-text('Pobierz')",
    ]
    # Do 3 prób: link podsumowania jest jednorazowy (reload = utrata pliku),
    # ale samo kliknięcie „Pobierz" można powtarzać. Zdarzało się (17.09.2026,
    # UW 400.10), że save_as kończył się bez błędu plikiem 0-bajtowym — stąd
    # twarda kontrola rozmiaru i ponowne kliknięcie zamiast ślepego zaufania.
    for proba in range(1, 4):
        # NAJPIERW czekamy aż przycisk się wyrenderuje, DOPIERO POTEM otwieramy
        # expect_download. Kazus 22.10.2026 (pismo 29): URL …/podsumowanie/ zgadza
        # się, zanim SPA narysuje przycisk; `is_visible()` nie czeka (timeout jest
        # ignorowany), więc wszystkie selektory wypadały od razu, nic nie klikano,
        # a expect_download wisiał 40 s do TimeoutError — przy liczniku strony
        # „Pozostały czas to 15 sekund". Strona podsumowania jest jednorazowa.
        sel, btn = _find_download_button(page, selectors, timeout_s=25)
        if btn is None:
            _dump(page, "no-download-button")
            raise RuntimeError(
                "Na stronie podsumowania nie pojawił się przycisk pobrania (25 s). "
                "Plik może jeszcze być na stronie — NIE zamykaj karty; odzyskaj ręcznie "
                "kliknięciem „Pobierz plik” albo skryptem z expect_download."
            )
        with page.expect_download(timeout=40_000) as dl_info:
            btn.click()
            print(f"  Pobieram przez: {sel}")
        download = dl_info.value
        blad = download.failure()
        download.save_as(str(out_path))
        rozmiar = out_path.stat().st_size if out_path.exists() else 0
        if rozmiar > 0 and not blad:
            break
        print(f"  ! Próba {proba}: pobrany plik ma {rozmiar} B"
              f"{f' (failure: {blad})' if blad else ''} — klikam ponownie.")
        time.sleep(2)
    else:
        raise RuntimeError(
            f"Pobieranie podpisanego PDF nie powiodło się (plik pusty): {out_path}")
    print(f"\n✓ Podpisany PDF: {out_path}  ({rozmiar} B)")

    # Wyświetl użytkownikowi do akceptacji (otwiera podgląd PDF na macOS)
    if open_result and sys.platform != "darwin":
        print("  (podgląd: na Decku otwórz plik w KOReaderze; xdg-open w trybie gry jest niewidoczny)")
    elif open_result:
        try:
            subprocess.run(["open", str(out_path)], timeout=10, check=False)
            print("  (otwarto podgląd do akceptacji)")
        except Exception as e:
            print(f"  (nie udało się otworzyć podglądu: {e})")

    return out_path
