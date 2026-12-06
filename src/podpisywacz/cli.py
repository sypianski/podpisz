"""podpisz — CLI do automatycznego podpisywania PDF na podpis.gov.pl (podpis zaufany, mObywatel)."""
import argparse
import os
import subprocess
import sys
from pathlib import Path

from .browser import open_context
from .podpis import MAX_PLIKOW, resume, sign


def _inne_przebiegi() -> list[str]:
    """Inne żywe procesy `podpisz` (współdzielimy jeden Chrome na porcie CDP —
    dwa równoległe przebiegi mieszają karty i nawzajem się psują)."""
    try:
        out = subprocess.run(["ps", "-eo", "pid,command"], capture_output=True, text=True).stdout
    except Exception:
        return []
    me = os.getpid()
    res = []
    for ln in out.splitlines()[1:]:
        pid, _, cmd = ln.strip().partition(" ")
        exe = cmd.split(" ", 1)[0].lower()
        # tylko procesy Pythona — nie fishowe/bashowe opakowania `fish -c '…podpisz…'`
        if pid.isdigit() and int(pid) != me and "bin/podpisz" in cmd and "python" in exe:
            res.append(f"{pid} {cmd[-90:]}")
    return res


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="podpisz",
        description="Podpisuje PDF na podpis.gov.pl (podpis zaufany, mObywatel). "
                    f"Do {MAX_PLIKOW} plików naraz: jeden upload, stempel w każdym, jeden kod QR.",
    )
    parser.add_argument("pliki", type=Path, nargs="*", metavar="plik.pdf",
                        help=f"PDF(-y) do podpisania (1–{MAX_PLIKOW})")
    parser.add_argument(
        "--x",
        type=float,
        default=None,
        metavar="MM",
        help="Pozioma pozycja stempla w mm od lewej (domyślnie: auto-wykrycie z PDF)",
    )
    parser.add_argument(
        "--y",
        type=float,
        default=None,
        metavar="MM",
        help="Pionowa pozycja stempla w mm od góry (domyślnie: auto-wykrycie z PDF)",
    )
    parser.add_argument(
        "--interaktywny",
        action="store_true",
        help="Zapytaj o pozycję zamiast używać domyślnej",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        metavar="PLIK.pdf",
        help="Ścieżka wyjściowa, tylko dla jednego pliku (domyślnie <nazwa>_podpisany.pdf obok źródła)",
    )
    parser.add_argument(
        "--no-open",
        action="store_true",
        help="Nie otwieraj podpisanego PDF do akceptacji (domyślnie otwiera)",
    )
    parser.add_argument(
        "--podglad",
        type=Path,
        default=None,
        metavar="PLIK.png",
        help="Zapisz screenshot podglądu PDF pod tą ścieżką",
    )
    parser.add_argument(
        "--login",
        action="store_true",
        help="Tylko otwórz przeglądarkę żeby się zalogować (nie podpisuj nic)",
    )
    parser.add_argument(
        "--dump",
        type=Path,
        default=None,
        metavar="KATALOG",
        help="Instrumentacja: zrzucaj URL+HTML+screenshot każdego kroku do KATALOG",
    )
    parser.add_argument(
        "--tylko-stempel",
        dest="tylko_stempel",
        action="store_true",
        help="Zatrzymaj się na podglądzie po ustawieniu stempla (NIE podpisuj; zostaw Chrome otwarte do oceny)",
    )
    parser.add_argument(
        "--auto",
        action="store_true",
        help="Nie czekaj na ręczne Zapisz — kliknij sam i jedź dalej (domyślnie: czekasz aż sam klikniesz Zapisz)",
    )
    parser.add_argument(
        "--wznow",
        action="store_true",
        help="Dołącz do otwartej strony podpisu (po „Zapisz”) i dokończ: Podpisz → QR → pobranie",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Nie przerywaj, gdy działa już inny przebieg podpisz na tym Chrome",
    )
    args = parser.parse_args()

    if not args.login:
        if not args.pliki:
            parser.error("podaj plik PDF do podpisania")
        if len(args.pliki) > MAX_PLIKOW:
            print(f"Błąd: podpis.gov.pl przyjmuje najwyżej {MAX_PLIKOW} plików w jednej sesji "
                  f"(podano {len(args.pliki)}). Podziel na paczki po {MAX_PLIKOW}.", file=sys.stderr)
            sys.exit(1)
        brak = [str(f) for f in args.pliki if not f.exists()]
        if brak:
            print(f"Błąd: nie ma pliku: {', '.join(brak)}", file=sys.stderr)
            sys.exit(1)
        nazwy = [f.name for f in args.pliki]
        if len(set(nazwy)) != len(nazwy):
            print(f"Błąd: powtarzające się nazwy plików {nazwy} — strona rozróżnia pliki po nazwie.",
                  file=sys.stderr)
            sys.exit(1)
        if args.out and len(args.pliki) > 1:
            print("Błąd: --out działa tylko dla jednego pliku.", file=sys.stderr)
            sys.exit(1)

    inne = _inne_przebiegi()
    if inne and not args.force:
        print("Błąd: na tym Chrome działa już inny przebieg podpisz — dwa naraz się psują:", file=sys.stderr)
        for i in inne:
            print(f"  · {i}", file=sys.stderr)
        print("Poczekaj aż skończy, zabij go (kill <pid>) albo użyj --force.", file=sys.stderr)
        sys.exit(2)

    ctx = open_context(activate=args.login)

    if args.login:
        from .podpis import URL_START
        page = ctx.new_page()
        print(f"Otwieram: {URL_START}")
        try:
            page.goto(URL_START, wait_until="networkidle", timeout=30_000)
        except Exception:
            pass  # timeout lub abort — sprawdzamy URL poniżej
        url = page.url
        print(f"URL: {url}")
        if "login.gov.pl" not in url and "moj.gov.pl" not in url and "epuap" not in url:
            print(f"UWAGA: nieoczekiwany URL — Cold Turkey może blokować stronę.")
            print(f"Spróbuj wyłączyć Cold Turkey na czas logowania.")
        print("\nZaloguj się w oknie Chrome (profil zaufany / mObywatel).")
        print("Po zalogowaniu naciśnij Enter tutaj…")
        input()
        ctx.close()
        return

    if args.wznow:
        signed = resume(
            args.pliki, ctx, dump_dir=args.dump, out_path=args.out,
            open_result=not args.no_open,
        )
        ctx.close()
        print("\nGotowe: " + ", ".join(map(str, signed)))
        return

    signed = sign(
        pdf_paths=args.pliki,
        ctx=ctx,
        sign_x_mm=args.x,
        sign_y_mm=args.y,
        preview_path=args.podglad,
        auto_place=not args.interaktywny,
        dump_dir=args.dump,
        out_path=args.out,
        open_result=not args.no_open,
        stop_after_stamp=args.tylko_stempel,
        confirm_stamp=not args.auto,
    )
    if args.tylko_stempel:
        print("\n(tryb --tylko-stempel: Chrome zostaje otwarte na podglądzie)")
        return  # NIE zamykaj ctx — zostaw kartę do oceny
    ctx.close()
    print("\nGotowe: " + ", ".join(map(str, signed or [])))


if __name__ == "__main__":
    main()
