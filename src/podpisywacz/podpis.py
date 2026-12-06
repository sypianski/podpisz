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


MAX_PLIKOW = 5  # podpis.gov.pl: do 5 plików w jednej sesji (≤ 25 MB łącznie)


def _lista_pdf(pdf_paths) -> list[Path]:
    pdfs = [Path(pdf_paths)] if isinstance(pdf_paths, (str, Path)) else [Path(x) for x in pdf_paths]
    if not pdfs:
        raise ValueError("Nie podano żadnego PDF.")
    if len(pdfs) > MAX_PLIKOW:
        raise ValueError(
            f"podpis.gov.pl przyjmuje najwyżej {MAX_PLIKOW} plików w jednej sesji, "
            f"podano {len(pdfs)}. Podziel na paczki po {MAX_PLIKOW}.")
    nazwy = [x.name for x in pdfs]
    if len(set(nazwy)) != len(nazwy):
        raise ValueError(f"Powtarzające się nazwy plików: {nazwy} — strona rozróżnia pliki po nazwie.")
    return pdfs


def _ustaw_dump(dump_dir: Path | None, wyczysc: bool) -> None:
    global _DUMP_DIR, _DUMP_SEQ
    if dump_dir is None:
        return
    dump_dir.mkdir(parents=True, exist_ok=True)
    if wyczysc:
        # stare zrzuty z wyższymi numerami mieszały się z nowym przebiegiem
        for f in dump_dir.glob("[0-9][0-9]-*"):
            try:
                f.unlink()
            except OSError:
                pass
    _DUMP_DIR, _DUMP_SEQ = dump_dir, 0
    print(f"Instrumentacja: zrzuty → {dump_dir}")


def sign(
    pdf_paths,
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
) -> list[Path] | None:
    """
    Wgrywa 1–5 PDF-ów JEDNYM uploadem, ustawia stempel w polu podpisu każdego
    z nich, po jednym skanie QR pobiera podpisane pliki. Zwraca listę ścieżek
    podpisanych plików (w kolejności wejścia).

    sign_x_mm / sign_y_mm = None → auto-wykrywanie pola podpisu z każdego PDF.
    confirm_stamp=True (domyślnie) → po auto-ustawieniu stempla w KAŻDYM pliku
    czeka, aż użytkownik sam kliknie „Zapisz” (może wpierw poprawić pozycję).
    confirm_stamp=False (--auto) → klika „Zapisz” sam.
    stop_after_stamp=True → ustawia stemple i zatrzymuje się w edytorze
    ostatniego pliku (bez „Podpisz”); NIE zamyka karty, zwraca None.
    out_path — tylko przy jednym pliku.
    """
    pdfs = _lista_pdf(pdf_paths)
    if out_path is not None and len(pdfs) > 1:
        raise ValueError("--out działa tylko dla jednego pliku.")
    _ustaw_dump(dump_dir, wyczysc=True)
    _remember_user_app()
    page = _new_page_background(ctx)
    try:
        page.goto(URL_START, wait_until="networkidle", timeout=30_000)
    except Exception:
        pass
    _guard_focus("po otwarciu karty")
    print(f"Wgrywam {len(pdfs)} plik(i/ów)…" if len(pdfs) > 1 else "Wgrywam plik…")
    signed = _upload_and_sign(
        page, pdfs, sign_x_mm, sign_y_mm, preview_path, auto_place,
        out_path=out_path, open_result=open_result,
        stop_after_stamp=stop_after_stamp, confirm_stamp=confirm_stamp,
    )
    if stop_after_stamp:
        return None  # zostaw kartę otwartą na podglądzie
    page.close()
    return signed


def resume(
    pdf_paths,
    ctx: BrowserContext,
    dump_dir: Path | None = None,
    out_path: Path | None = None,
    open_result: bool = True,
) -> list[Path]:
    """`--wznow`: dołącza do JUŻ otwartej strony podpisu (/ui/wp/<sesja>/preview
    z widocznym „Podpisz"), po „Zapisz" w edytorze stempla, i dokańcza flow
    (Podpisz → mObywatel → QR → pobranie). Ratunek, gdy pierwotny przebieg padł
    albo utknął po bramce. Te same pliki (1–5) co w przebiegu pierwotnym."""
    pdfs = _lista_pdf(pdf_paths)
    _ustaw_dump(dump_dir, wyczysc=False)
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
    _check_listed(page, pdfs)
    return _finish_from_sign_page(page, pdfs, [out_path] if out_path else None, open_result)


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
    pdfs: list[Path],
    sign_x_mm: float | None,
    sign_y_mm: float | None,
    preview_path: Path | None,
    auto_place: bool,
    out_path: Path | None = None,
    open_result: bool = True,
    stop_after_stamp: bool = False,
    confirm_stamp: bool = True,
) -> list[Path] | None:
    global _USER_APP
    # Krok 1: upewnij się, że jesteśmy na stronie uploadu podpis.gov.pl
    if "podpis.gov.pl" not in page.url:
        try:
            page.goto(URL_START, wait_until="networkidle", timeout=30_000)
        except Exception:
            pass
    _wait_idle(page)

    # Krok 2: wgraj pliki — input (ukryty, ng-hide, `multiple`) obsługuje Playwright.
    # Wszystkie pliki JEDNYM set_input_files — strona przyjmuje do 5 na sesję.
    file_input = page.locator("input[type='file']").first
    file_input.set_input_files([str(x) for x in pdfs], timeout=15_000)
    print("✓ Plik wgrany." if len(pdfs) == 1 else f"✓ Wgrane pliki: {', '.join(x.name for x in pdfs)}")
    _guard_focus("po uploadzie")
    _pause(page, 1 + 0.5 * len(pdfs))
    _close_klauzula(page)
    _dump(page, "upload")

    # Krok 3: „Dalej" → strona podpisu z listą dokumentów (/preview); dawniej przy
    # jednym pliku od razu edytor (/preview/pdf/{id}). Po uploadzie przycisk bywa
    # renderowany z opóźnieniem — czekamy na niego, a jak nie przyjdzie, przerywamy.
    if "/preview/pdf/" not in page.url:
        if not _click_button_wait(
            page, ["Dalej", "Kontynuuj", "Next"], label="Dalej", timeout_s=40
        ):
            raise RuntimeError(
                "Po wgraniu PDF nie pojawił się przycisk „Dalej” (40 s) — upload "
                "mógł się nie przetworzyć. Przerywam — nic nie podpisano."
            )
        _wait_idle(page)
        _pause(page, 1)
        _close_klauzula(page)

    # Krok 4–6 dla KAŻDEGO pliku: edytor stempla (/preview/pdf/{id}, osobny id
    # per plik) → stempel → „Zapisz” (człowiek albo --auto) → powrót do listy.
    n = len(pdfs)
    for i, pdf in enumerate(pdfs, 1):
        etyk = f"[{i}/{n}] {pdf.name}: " if n > 1 else ""
        _open_editor(page, pdf.name, pierwszy=(i == 1))
        _dump(page, f"stamp-page-{i}" if n > 1 else "stamp-page")
        if not _editor_present(page):
            raise RuntimeError(
                f"{etyk}nie wszedłem w edytor pozycji stempla (URL: {page.url}). "
                "Strona wyglądała inaczej niż zwykle. Przerywam — nic nie podpisano."
            )
        x_mm, y_mm, target_page = sign_x_mm, sign_y_mm, 1
        pw, ph = A4_W_MM, A4_H_MM
        if auto_place and (x_mm is None or y_mm is None):
            det = _detect_signature_field(pdf)
            if det:
                x_mm, y_mm, target_page, total_pages = det
                pw, ph = _pdf_page_mm(pdf, target_page)
                print(f"  {etyk}pole podpisu z PDF: ({x_mm:.0f} mm, {y_mm:.0f} mm), "
                      f"strona {target_page}/{total_pages}")
            else:
                print(f"  {etyk}(auto-pozycja: nie wykryto kotwicy — domyślna pozycja)")
        if x_mm is None:
            x_mm = SIGN_X_MM_DEFAULT
        if y_mm is None:
            y_mm = SIGN_Y_MM_DEFAULT
        _place_stamp(page, x_mm, y_mm, auto_place, target_page=target_page,
                     page_w_mm=pw, page_h_mm=ph)
        _guard_focus("po ustawieniu stempla")
        _dump(page, f"stamp-placed-{i}" if n > 1 else "stamp-placed")
        if preview_path is not None and i == 1:
            try:
                page.screenshot(path=str(preview_path))
            except Exception:
                pass

        if stop_after_stamp:
            if i < n:
                # zapisz pozycję (to tylko wizualizacja, nic nie podpisuje) i dalej
                _click_button(page, ["Zapisz"], label="Zapisz")
                if not _wait_for_sign_page(page, timeout_s=30, must_leave_editor=False):
                    raise RuntimeError(f"{etyk}po „Zapisz” nie wróciłem do listy dokumentów.")
                continue
            _close_klauzula(page)  # czysty widok do oceny
            print("\n⏸  STOP na podglądzie — " + ("stemple ustawione" if n > 1 else "stempel ustawiony")
                  + ", NIE podpisuję.")
            if n > 1:
                print("   Edytor ostatniego pliku zostaje otwarty; pozostałe zapisane —")
                print("   „Anuluj” wraca do listy, „Pokaż podgląd dokumentu” pokaże każdy.")
            print("   Oceń pozycję w oknie Chrome. Karta zostaje otwarta.")
            return None

        _close_klauzula(page)
        if confirm_stamp:
            # BRAMKA POTWIERDZENIA (dla każdego pliku): user ogląda auto-pozycję,
            # ew. sam przesuwa stempel i sam klika „Zapisz”. Czekamy na STAN
            # DOCELOWY: zniknięcie edytora i widoczny „Podpisz” na liście.
            # Fokus dopiero TU — wcześniej przeglądarka pracuje w tle.
            _USER_APP = None  # od teraz Chrome ma fokus — człowiek działa w oknie
            _activate_chrome()
            try:
                page.bring_to_front()
            except Exception:
                pass
            print(f"  [fokus] aktywacja Chrome (bramka) {time.strftime('%H:%M:%S')}")
            print(f"\n⏸  {etyk}stempel ustawiony automatycznie. Sprawdź/popraw pozycję w Chrome,")
            if i < n:
                print("   a gdy będzie OK — kliknij „Zapisz”. Potem sam otworzę następny plik.")
            else:
                print("   a gdy będzie OK — kliknij „Zapisz” i NIE ruszaj już przeglądarki.")
            print("   Czekam… (do 30 min)")
            if not _wait_for_sign_page(page, timeout_s=1800):
                raise RuntimeError(
                    f"{etyk}nie wróciłem na stronę podpisu — albo nie kliknąłeś „Zapisz” "
                    "w oknie Chrome (czekałem do 30 min), albo edytor stempla się nie "
                    "ustawił. Przerywam — nic nie podpisano."
                )
        else:
            # tryb --auto: klikamy „Zapisz" sami, potem czekamy na stronę podpisu
            _click_button(page, ["Zapisz", "Save", "Zatwierdź"], label="Zapisz")
            _wait_for_sign_page(page, timeout_s=30, must_leave_editor=False)
        _wait_idle(page)
        _close_klauzula(page)

    _check_listed(page, pdfs)
    outs = [out_path] if out_path is not None else None
    return _finish_from_sign_page(page, pdfs, outs, open_result)


def _open_editor(page: Page, name: str, pierwszy: bool = False) -> None:
    """Z listy dokumentów (/preview) otwiera edytor stempla pliku `name`
    (przycisk „Pokaż podgląd dokumentu <nazwa>”). Każdy plik ma własny
    edytor /preview/pdf/{id}; po „Zapisz” strona wraca do listy."""
    if pierwszy and "/preview/pdf/" in _live_url(page):
        return  # stary wariant: „Dalej” prowadzi wprost do edytora (jeden plik)
    btn = page.get_by_role("button", name=f"Pokaż podgląd dokumentu {name}", exact=True)
    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            if btn.count() and btn.first.is_visible():
                btn.first.click()
                break
        except Exception:
            pass
        _pause(page, 0.5)
    else:
        # zapas: jedyny plik — pierwszy przycisk podglądu
        if not _click_button_wait(page, ["Pokaż podgląd dokumentu", "Pokaż podgląd"],
                                  label=f"Pokaż podgląd ({name})", timeout_s=10):
            raise RuntimeError(f"Nie znalazłem podglądu dokumentu {name} na liście.")
    try:
        page.wait_for_url("**/preview/pdf/**", timeout=15_000)
    except Exception:
        pass
    _wait_idle(page)
    try:
        page.locator("#signature").first.wait_for(state="visible", timeout=10_000)
    except Exception:
        pass
    _pause(page, 0.8)
    _close_klauzula(page)


def _check_listed(page: Page, pdfs: list[Path]) -> None:
    """Sprawdza, że na liście do podpisu są wszystkie pliki (i tylko one)."""
    try:
        nazwy = page.evaluate(
            "() => [...document.querySelectorAll('button[aria-label^=\"Pokaż podgląd dokumentu \"]')]"
            ".map(b => b.getAttribute('aria-label').slice('Pokaż podgląd dokumentu '.length))")
    except Exception:
        return
    if not nazwy:
        return  # inny układ strony — nie blokujemy
    brak = [x.name for x in pdfs if x.name not in nazwy]
    obce = [nm for nm in nazwy if nm not in {x.name for x in pdfs}]
    if brak or obce:
        raise RuntimeError(
            f"Lista dokumentów na stronie nie zgadza się z plikami: brak {brak}, "
            f"nadmiarowe {obce}. Przerywam — nic nie podpisano.")
    print(f"  ✓ Na liście do podpisu: {len(nazwy)} plik(i/ów).")


def _finish_from_sign_page(
    page: Page, pdfs: list[Path], out_paths: list[Path] | None, open_result: bool
) -> list[Path]:
    """Kroki 7–10: od strony podpisu (/preview, widoczny „Podpisz") do pobrania
    podpisanych plików. Wydzielone, żeby `--wznow` mogło dołączyć do już otwartej
    strony podpisu, gdy pierwotny przebieg padł po „Zapisz"."""
    _dump(page, "sign-page")

    # Krok 7: „Podpisz" → strona wyboru metody podpisu (/signature/select)
    if not _click_button(page, ["Podpisz", "Zatwierdź i podpisz", "Sign"], label="Podpisz"):
        print("  ! Nie znalazłem przycisku 'Podpisz' — sprawdź ekran przeglądarki.")
    _wait_idle(page, timeout=15_000)
    print(f"  URL po Podpisz: {page.url}")
    _dump(page, "after-podpisz")

    # Krok 8: wybór metody „Aplikacja mObywatel" → ekran z kodem QR
    _choose_mobywatel(page)
    _dump(page, "mobywatel-qr")

    # Krok 9: użytkownik skanuje QR (JEDEN dla wszystkich plików) i zatwierdza.
    _activate_chrome()
    try:
        page.bring_to_front()
    except Exception:
        pass
    ile = f" (jeden kod podpisuje wszystkie {len(pdfs)} pliki)" if len(pdfs) > 1 else ""
    print(f"\n>>> ZESKANUJ kod QR w oknie Chrome aplikacją mObywatel{ile},")
    print("    potem w aplikacji wybierz „Udostępnij dane”. (czekam do 6 minut)")
    if not _wait_for_mobywatel(page, timeout_s=360):
        raise RuntimeError(
            "Nie wykryto strony podsumowania po zatwierdzeniu — sprawdź okno Chrome "
            "i zrzuty w katalogu --dump."
        )

    # Krok 10: pobierz podpisane pliki (i otwórz do akceptacji)
    return _download_signed(page, pdfs, out_paths=out_paths, open_result=open_result)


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
        _pause(page, 1)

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
    page: Page, x_mm: float, y_mm: float, auto_place: bool, target_page: int = 1,
    page_w_mm: float = A4_W_MM, page_h_mm: float = A4_H_MM,
) -> tuple[float, float] | None:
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
        return None

    return _auto_drag_stamp(page, x_mm, y_mm, target_page=target_page,
                            page_w_mm=page_w_mm, page_h_mm=page_h_mm)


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
            _pause(page, 1.2)
            print(f"  Edytor → strona {target_page}")
            return
    except Exception:
        pass
    try:
        btn = page.locator("button[aria-label*='ostatniej strony']").first
        if btn.is_visible(timeout=2_000):
            btn.click()
            _pause(page, 1.2)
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
        _pause(page, 0.8)
        return page.evaluate(
            "() => { const cs=[...document.querySelectorAll('canvas')]"
            ".filter(c=>c.width>50); const c=cs[cs.length-1]; if(!c) return null;"
            " const r=c.getBoundingClientRect();"
            " return {x:r.x, y:r.y, w:r.width, h:r.height}; }"
        )
    except Exception:
        return None


_GEOM_JS = """() => {
  const s = document.querySelector('#signature');
  const b = document.querySelector('.signature-container.boundary') || document.querySelector('.boundary');
  if (!s || !b) return null;
  const sr = s.getBoundingClientRect(), br = b.getBoundingClientRect();
  return {sx: sr.x, sy: sr.y, sw: sr.width, sh: sr.height,
          bx: br.x, by: br.y, bw: br.width, bh: br.height, vh: innerHeight};
}"""

# Wolny pas u góry widoku (pasek gov.pl bywa przyklejony) i u dołu
_GORA_PX = 80
_DOL_PX = 10


def _stamp_geom(page: Page) -> dict | None:
    """Prostokąty stempla i strony (`.boundary` = strona PDF) w układzie widoku."""
    try:
        return page.evaluate(_GEOM_JS)
    except Exception:
        return None


def _stamp_mm(g: dict, page_w_mm: float = A4_W_MM, page_h_mm: float = A4_H_MM) -> tuple[float, float]:
    """Środek stempla w mm od lewego górnego rogu strony — z MODELU edytora
    (pozycja względem `.boundary`), czyli tak, jak gov.pl naniesie go na PDF."""
    return ((g["sx"] - g["bx"] + g["sw"] / 2) / g["bw"] * page_w_mm,
            (g["sy"] - g["by"] + g["sh"] / 2) / g["bh"] * page_h_mm)


def _auto_drag_stamp(
    page: Page, x_mm: float, y_mm: float, target_page: int = 1,
    page_w_mm: float = A4_W_MM, page_h_mm: float = A4_H_MM,
) -> tuple[float, float] | None:
    """Przeciąga `#signature` tak, by jego środek trafił w (x_mm, y_mm) od
    lewego górnego rogu strony `target_page`. Zwraca końcową pozycję (mm)
    odczytaną z edytora.

    CDK reaguje tylko na zdarzenia myszy (ustawienie `transform` z JS nie
    zmienia modelu, „Zapisz” by go nie zachował), a mysz nie wyjedzie poza
    widok. Dlatego: gesty płynne (krok ~15 px), cel poza widokiem → gest do
    krawędzi widoku, przewinięcie okna, kolejny gest. Pętla kończy się, gdy
    pozycja z MODELU (stempel względem strony) jest ≤ 1,5 mm od celu.

    Historia: kazus 23.10.2026 — stary dociąg mini-krokami
    przewijał stronę górną krawędzią do widoku i ciągnął mysz do celu leżącego
    pod dolną krawędzią okna; stempel stawał na krawędzi ekranu, ~38 mm za
    wysoko. Chwyt: 75 % wysokości stempla — w środku hit-test łapie obrazek
    i CDK nie startuje dragu (odkrycie 18.09.2026, Chrome 152)."""
    _goto_editor_page(page, target_page)
    _close_banners(page)
    _current_canvas_rect(page)  # strona w widoku
    tfx, tfy = x_mm / page_w_mm, y_mm / page_h_mm
    err_mm = 1e9
    for _krok in range(14):
        g = _stamp_geom(page)
        if not g:
            print("  ! Brak stempla/strony w edytorze — pomijam auto-drag (przesuń ręcznie).")
            return None
        cx_mm, cy_mm = _stamp_mm(g, page_w_mm, page_h_mm)
        err_mm = ((cx_mm - x_mm) ** 2 + (cy_mm - y_mm) ** 2) ** 0.5
        if err_mm <= 1.5:
            break
        sw, sh, vh = g["sw"], g["sh"], g["vh"]
        gora, dol = _GORA_PX, vh - _DOL_PX
        # stempel (całość) poza bezpiecznym pasem widoku → przewiń, by był na środku
        if g["sy"] < gora or g["sy"] + sh > dol:
            page.evaluate(f"window.scrollBy(0, {g['sy'] + sh / 2 - (gora + dol) / 2})")
            _pause(page, 0.4)
            continue
        # docelowy środek stempla w układzie widoku (CDK i tak trzyma go w stronie)
        tcx = g["bx"] + min(max(tfx * g["bw"], sw / 2), g["bw"] - sw / 2)
        tcy = g["by"] + min(max(tfy * g["bh"], sh / 2), g["bh"] - sh / 2)
        dx = tcx - (g["sx"] + sw / 2)
        dy = tcy - (g["sy"] + sh / 2)
        # pionowo tylko tyle, by stempel został w bezpiecznym pasie widoku
        dy_ok = min(max(dy, gora - g["sy"]), dol - (g["sy"] + sh))
        gx, gy = g["sx"] + sw / 2, g["sy"] + sh * 0.75
        ex, ey = gx + dx, gy + dy_ok
        page.mouse.move(gx, gy)
        _pause(page, 0.1)
        page.mouse.down()
        _pause(page, 0.1)
        page.mouse.move(ex, ey, steps=max(5, int(((ex - gx) ** 2 + (ey - gy) ** 2) ** 0.5 / 15)))
        page.mouse.up()
        _pause(page, 0.3)
        if abs(dy_ok - dy) > 1:
            # cel dalej niż widok: przewiń o resztę, ale tak, by stempel nie uciekł z pasa
            g2 = _stamp_geom(page) or g
            if dy > 0:
                przesun = min(dy - dy_ok, g2["sy"] - gora)
            else:
                przesun = max(dy - dy_ok, g2["sy"] + sh - dol)
            page.evaluate(f"window.scrollBy(0, {przesun})")
            _pause(page, 0.4)
    g = _stamp_geom(page)
    if not g:
        return None
    cx_mm, cy_mm = _stamp_mm(g, page_w_mm, page_h_mm)
    err_mm = ((cx_mm - x_mm) ** 2 + (cy_mm - y_mm) ** 2) ** 0.5
    if err_mm > 3.0:
        print(f"  ⚠ Stempel {err_mm:.0f} mm od celu: jest ({cx_mm:.0f}, {cy_mm:.0f}) mm, "
              f"cel ({x_mm:.0f}, {y_mm:.0f}) mm — popraw ręcznie.")
    else:
        print(f"✓ Stempel ustawiony: ({cx_mm:.0f} mm, {cy_mm:.0f} mm), strona {target_page} "
              f"(cel {x_mm:.0f}, {y_mm:.0f}; odchyłka {err_mm:.1f} mm).")
    # pokaż człowiekowi stempel na środku widoku
    try:
        page.evaluate(f"window.scrollBy(0, {g['sy'] + g['sh'] / 2 - g['vh'] / 2})")
    except Exception:
        pass
    return cx_mm, cy_mm


# Formuła pod nazwiskiem, którą generator pism wstawia przy podpisie elektronicznym
# (warianty pl/en/it).
_FORMULA_RE = re.compile(
    r"/\s*(dokument\s+podpisany\s+elektronicznie|signed\s+electronically|"
    r"firmato\s+elettronicamente)\s*/", re.I)
# Wysokość pola podpisu w generatorze pism (pole 51,9 × 25,2 mm)
POLE_H_MM = 25.2


def _pdf_lines(pdf_path: Path) -> list[dict] | None:
    """Strony PDF jako listy linii tekstu z `pdftotext -bbox` (współrzędne w pt,
    od lewego górnego rogu). Strona: {"w", "h", "lines": [{"t", "x0", "y0", "x1", "y1"}]}."""
    try:
        out = subprocess.run(
            ["pdftotext", "-bbox", str(pdf_path), "-"],
            capture_output=True, text=True, timeout=30,
        ).stdout
    except Exception as e:
        print(f"  (auto-pozycja: pdftotext nie zadziałał: {e})")
        return None
    word_re = re.compile(
        r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">([^<]*)</word>')
    page_re = re.compile(r'<page width="([\d.]+)" height="([\d.]+)">')
    pages: list[dict] = []
    for line in out.splitlines():
        pm = page_re.search(line)
        if pm:
            pages.append({"w": float(pm.group(1)), "h": float(pm.group(2)), "words": []})
            continue
        wm = word_re.search(line)
        if wm and pages:
            x0, y0, x1, y1 = (float(wm.group(i)) for i in range(1, 5))
            pages[-1]["words"].append((y0, x0, x1, y1, wm.group(5)))
    for pg in pages:
        lines: list[dict] = []
        for y0, x0, x1, y1, t in sorted(pg.pop("words")):
            ln = lines[-1] if lines else None
            if ln and abs(ln["y0"] - y0) < 3.0:
                ln["w"].append((x0, t))
                ln["x0"], ln["x1"] = min(ln["x0"], x0), max(ln["x1"], x1)
                ln["y1"] = max(ln["y1"], y1)
            else:
                lines.append({"w": [(x0, t)], "x0": x0, "y0": y0, "x1": x1, "y1": y1})
        for ln in lines:
            ln["t"] = " ".join(t for _x, t in sorted(ln.pop("w")))
        pg["lines"] = lines
    return pages


def _detect_signature_field(pdf_path: Path) -> tuple[float, float, int, int] | None:
    """Wykrywa środek pola podpisu w PDF (pismo z formułą podpisu elektronicznego). Zwraca (x_mm, y_mm,
    strona_1based, liczba_stron) — środek pola od lewego górnego rogu strony.
    None, gdy brak kotwicy albo pdftotext.

    Geometria (generator pism, podpis elektroniczny):
        pożegnanie („Z poważaniem”)
        [puste pole podpisu 51,9 × 25,2 mm]
        imię i nazwisko
        /dokument podpisany elektronicznie/   ← kotwica

    Środek pola = środek przerwy między dolną krawędzią pożegnania a górną
    krawędzią nazwiska; poziomo — środek bloku nazwisko + formuła.
    (Przyczyna „przestał trafiać”, 6.12.2026: dawna reguła „górna krawędź
    formuły − 16 mm” sadzała stempel 26,5 mm wysokości ~6 mm za nisko, na
    nazwisku, a x liczony tylko ze słów „podpisany elektronicznie/” przesuwał
    go ~8 mm w prawo.)"""
    pages = _pdf_lines(pdf_path)
    if not pages:
        return None
    total = len(pages)
    for pi in range(total - 1, -1, -1):
        lines = pages[pi]["lines"]
        idx = [i for i, ln in enumerate(lines) if _FORMULA_RE.search(ln["t"])]
        if not idx:
            # zapas: stara heurystyka („podpisany” + „elektronicznie” w jednej linii)
            idx = [i for i, ln in enumerate(lines)
                   if "podpisany" in ln["t"].lower() and "elektronicznie" in ln["t"].lower()]
        if not idx:
            continue
        f = lines[idx[-1]]
        powyzej = [ln for ln in lines if ln["y1"] <= f["y0"] + 1.0 and ln is not f]
        # nazwisko: najbliższa linia nad formułą (≤ 10 mm)
        nazw = max(powyzej, key=lambda ln: ln["y0"], default=None)
        if nazw is not None and f["y0"] - nazw["y1"] > 10.0 / PT2MM:
            nazw = None
        if nazw is not None:
            x0, x1 = min(f["x0"], nazw["x0"]), max(f["x1"], nazw["x1"])
            nad = [ln for ln in powyzej if ln["y1"] <= nazw["y0"] - 1.0]
            pozeg = max(nad, key=lambda ln: ln["y1"], default=None)
            gora_nazw = nazw["y0"]
        else:
            x0, x1, pozeg, gora_nazw = f["x0"], f["x1"], None, f["y0"]
        x_mm = (x0 + x1) / 2.0 * PT2MM
        gora_nazw_mm = gora_nazw * PT2MM
        if pozeg is not None and 18.0 <= gora_nazw_mm - pozeg["y1"] * PT2MM <= 60.0:
            y_mm = (pozeg["y1"] * PT2MM + gora_nazw_mm) / 2.0
        else:
            # brak pożegnania nad polem (np. na poprzedniej stronie) — pole
            # o wysokości 25,2 mm leży tuż nad nazwiskiem
            y_mm = gora_nazw_mm - POLE_H_MM / 2.0 - 1.0
        return (x_mm, max(y_mm, 0.0), pi + 1, total)
    return None


def _pdf_page_mm(pdf_path: Path, strona: int) -> tuple[float, float]:
    """Wymiary strony `strona` w mm (domyślnie A4, gdy pdftotext zawiedzie)."""
    pages = _pdf_lines(pdf_path) or []
    if 1 <= strona <= len(pages):
        return pages[strona - 1]["w"] * PT2MM, pages[strona - 1]["h"] * PT2MM
    return A4_W_MM, A4_H_MM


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
                _pause(page, 0.3)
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
                _pause(page, 0.4)
                print("  Zamknięto okienko cookie.")
                break
        except Exception:
            pass
        _pause(page, 0.5)  # is_visible nie czeka mimo timeout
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
                _pause(page, 0.3)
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
        _pause(page, 0.8)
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


_ZNAK_RE = re.compile(r"\bJS\.\d{4}\.\d{3}\.\d+\b")


def _odcisk(pdf: Path) -> tuple[str | None, str]:
    """(znak JS z 1. strony albo None, początek tekstu 1. strony bez białych znaków)
    — do sprawdzenia, że pobrany podpisany plik to ten sam dokument co źródło."""
    try:
        t = subprocess.run(["pdftotext", "-f", "1", "-l", "1", str(pdf), "-"],
                           capture_output=True, text=True, timeout=30).stdout
    except Exception:
        t = ""
    m = _ZNAK_RE.search(t)
    return (m.group(0) if m else None), re.sub(r"\s+", "", t)


def _pasuje(zrodlo: Path, podpisany: Path) -> bool | None:
    """True/False = zgodny/niezgodny; None = nie da się ocenić (brak pdftotext/tekstu)."""
    zn_z, t_z = _odcisk(zrodlo)
    zn_p, t_p = _odcisk(podpisany)
    if zn_z and zn_p:
        return zn_z == zn_p
    if t_z and t_p:
        # wycinki z różnych miejsc strony (nagłówek pism jest wspólny — sam
        # początek tekstu nie rozróżnia pism); stempel może wtrącić swój tekst
        n = len(t_z)
        wycinki = [t_z[k:k + 60] for k in (n // 5, n // 2, 4 * n // 5)] if n > 200 else [t_z]
        return all(w in t_p for w in wycinki)
    return None


def _dopasuj(pdfs: list[Path], pobrane: list[tuple[str, Path]]) -> list[Path | None]:
    """Przypisuje pobrane pliki (nazwa z aria-label, ścieżka) do źródeł: najpierw
    po nazwie (o ile treść nie przeczy), potem po treści (znak JS / tekst)."""
    wolne = list(pobrane)
    wynik: list[Path | None] = []
    for src in pdfs:
        traf = next((pb for pb in wolne if pb[0] == src.name and _pasuje(src, pb[1]) is not False), None)
        if traf is None:  # nazwa zmieniona przez stronę — po treści
            traf = next((pb for pb in wolne if _pasuje(src, pb[1])), None)
        if traf is not None:
            wolne.remove(traf)
        wynik.append(traf[1] if traf else None)
    return wynik


def _download_signed(
    page: Page,
    pdfs: list[Path],
    out_paths: list[Path] | None = None,
    open_result: bool = True,
) -> list[Path]:
    """Pobiera podpisane pliki ze strony „Podpisane dokumenty” — KAŻDY osobno
    przyciskiem ⤓ (`aria-label="Pobierz plik <nazwa>"`, czysty PDF). Zbiorczy
    „Pobierz podpisane dokumenty” pakuje ZIP — omijamy.

    Nazwa wyniku: <stem>_podpisany.pdf obok źródła (albo out_paths przy jednym
    pliku). Dopasowanie pliku do źródła: nazwa z aria-label, potwierdzona znakiem
    JS (albo tekstem) z pierwszej strony przez pdftotext."""
    if out_paths is None:
        outs = [x.with_name(x.stem + "_podpisany.pdf") for x in pdfs]
    else:
        outs = [Path(o) if Path(o).suffix.lower() == ".pdf" else Path(o).with_suffix(".pdf")
                for o in out_paths]
    for o in outs:
        o.parent.mkdir(parents=True, exist_ok=True)

    sel_plik = "button[aria-label^='Pobierz plik'], a[aria-label^='Pobierz plik']"
    selectors = [
        sel_plik,
        "a[download]",
        "button:has-text('Pobierz podpisane dokumenty')",
        "button:has-text('Pobierz'), a:has-text('Pobierz')",
    ]
    # NAJPIERW czekamy aż przyciski się wyrenderują, DOPIERO POTEM expect_download.
    # Kazus 22.10.2026 (pismo 29): URL …/podsumowanie/ zgadza się, zanim SPA
    # narysuje przycisk; `is_visible()` nie czeka. Strona podsumowania jest
    # jednorazowa (licznik ~15 s) — reload = utrata plików.
    sel, btn = _find_download_button(page, selectors, timeout_s=25)
    if btn is None:
        _dump(page, "no-download-button")
        raise RuntimeError(
            "Na stronie podsumowania nie pojawił się przycisk pobrania (25 s). "
            "Pliki mogą jeszcze być na stronie — NIE zamykaj karty; odzyskaj ręcznie "
            "kliknięciem „Pobierz plik” albo skryptem z expect_download."
        )
    # chwila na dorysowanie wszystkich wierszy (wiele plików)
    if len(pdfs) > 1:
        deadline = time.time() + 8
        while time.time() < deadline and page.locator(sel_plik).count() < len(pdfs):
            _pause(page, 0.3)

    def _pobierz(przycisk, cel: Path, opis: str) -> int:
        """Do 3 prób: zdarzało się (17.09.2026), że save_as dawał plik 0 B."""
        for proba in range(1, 4):
            with page.expect_download(timeout=40_000) as dl_info:
                przycisk.click()
                print(f"  Pobieram {opis}")
            download = dl_info.value
            blad = download.failure()
            download.save_as(str(cel))
            rozmiar = cel.stat().st_size if cel.exists() else 0
            if rozmiar > 0 and not blad:
                return rozmiar
            print(f"  ! Próba {proba}: {cel.name} ma {rozmiar} B"
                  f"{f' (failure: {blad})' if blad else ''} — klikam ponownie.")
            _pause(page, 2)
        raise RuntimeError(f"Pobieranie podpisanego PDF nie powiodło się (plik pusty): {cel}")

    wyniki: list[Path] = []
    if len(pdfs) == 1 and page.locator(sel_plik).count() <= 1:
        rozmiar = _pobierz(btn, outs[0], f"przez: {sel}")
        print(f"\n✓ Podpisany PDF: {outs[0]}  ({rozmiar} B)")
        if _pasuje(pdfs[0], outs[0]) is False:
            print(f"  ⚠ Treść pobranego pliku NIE zgadza się ze źródłem {pdfs[0].name} — sprawdź!")
        wyniki = [outs[0]]
    else:
        # Najpierw ściągnij wszystko (strona jest jednorazowa), potem dopasuj.
        tmp = outs[0].parent / f".podpisz-pobrane-{int(time.time())}"
        tmp.mkdir(parents=True, exist_ok=True)
        pobrane: list[tuple[str, Path]] = []
        przyciski = page.locator(sel_plik)
        for k in range(przyciski.count()):
            b = przyciski.nth(k)
            etyk = (b.get_attribute("aria-label") or "")
            nazwa = etyk[len("Pobierz plik"):].strip()
            cel = tmp / f"{k:02d}.pdf"
            try:
                _pobierz(b, cel, nazwa or f"plik {k + 1}")
                pobrane.append((nazwa, cel))
            except Exception as e:  # nie przerywaj — reszta plików czeka na jednorazowej stronie
                print(f"  ! Nie pobrałem {nazwa or k + 1}: {e}")
                _dump(page, f"download-fail-{k + 1}")
        for src, out, traf in zip(pdfs, outs, _dopasuj(pdfs, pobrane)):
            if traf is None:
                print(f"  ! Nie dopasowałem podpisanego pliku do {src.name} — "
                      f"pobrane zostały w {tmp}")
                continue
            traf.replace(out)
            print(f"✓ Podpisany PDF: {out}  ({out.stat().st_size} B)")
            wyniki.append(out)
        if not any(tmp.iterdir()):
            try:
                tmp.rmdir()
            except OSError:
                pass
        if len(wyniki) != len(pdfs):
            raise RuntimeError(
                f"Pobrano i dopasowano {len(wyniki)} z {len(pdfs)} plików — sprawdź {tmp}.")

    # Wyświetl użytkownikowi do akceptacji (otwiera podgląd PDF na macOS)
    if open_result and sys.platform != "darwin":
        print("  (podgląd: na Decku otwórz plik w KOReaderze; xdg-open w trybie gry jest niewidoczny)")
    elif open_result:
        try:
            subprocess.run(["open", *map(str, wyniki)], timeout=10, check=False)
            print("  (otwarto podgląd do akceptacji)")
        except Exception as e:
            print(f"  (nie udało się otworzyć podglądu: {e})")

    return wyniki
