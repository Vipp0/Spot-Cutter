"""
Controllo delle traduzioni dell'interfaccia.

Cerca nel codice tutti i testi passati a t() e li confronta con lingua_en.json: dice quali non
hanno ancora la traduzione inglese, quali traduzioni non servono più e dove i segnaposto ({n},
{nome}...) non coincidono tra italiano e inglese. Da lanciare dopo ogni modifica ai testi.

    python tools/traduzioni.py              controlla e basta
    python tools/traduzioni.py --aggiorna   aggiunge a lingua_en.json i testi nuovi (vuoti, da
                                            tradurre) e toglie quelli che il codice non usa più
"""
import argparse
import ast
import json
import os
import string
import sys

QUI = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(QUI)
FILE_EN = os.path.join(REPO, "lingua_en.json")
SORGENTI = ["main.py", "avvio.py", "aggiornamento.py", "utils.py", "video_engine.py"]


def testi_nel_codice() -> dict:
    """{testo italiano: "file:riga"} di ogni t("...") del programma."""
    trovati = {}
    for nome in SORGENTI:
        albero = ast.parse(open(os.path.join(REPO, nome), encoding="utf-8").read())
        for n in ast.walk(albero):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "t" and n.args:
                a = n.args[0]
                if isinstance(a, ast.Constant) and isinstance(a.value, str):
                    trovati.setdefault(a.value, f"{nome}:{n.lineno}")
                else:
                    print(f"⚠️  {nome}:{n.lineno}: t() con un testo non scritto per intero, non traducibile")
    return trovati


def segnaposto(testo: str) -> set:
    try:
        return {campo for _, campo, _, _ in string.Formatter().parse(testo) if campo is not None}
    except ValueError:
        return {"<graffe sbagliate>"}


def main():
    ap = argparse.ArgumentParser(description="Controllo delle traduzioni")
    ap.add_argument("--aggiorna", action="store_true")
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    codice = testi_nel_codice()
    try:
        en = json.load(open(FILE_EN, encoding="utf-8"))
    except FileNotFoundError:
        en = {}

    mancanti = [k for k in codice if not en.get(k)]
    inutili = [k for k in en if k not in codice]
    diversi = [k for k, v in en.items() if v and k in codice and segnaposto(k) != segnaposto(v)]

    for k in diversi:
        print(f"❌ segnaposto diversi ({codice[k]}):\n   it: {k!r}\n   en: {en[k]!r}")
    for k in mancanti:
        print(f"·  senza traduzione ({codice[k]}): {k!r}")
    for k in inutili:
        print(f"·  non più usato: {k!r}")
    print(f"\n{len(codice)} testi, {len(codice) - len(mancanti)} tradotti, {len(mancanti)} da tradurre, "
          f"{len(inutili)} non più usati, {len(diversi)} con segnaposto diversi.")

    if args.aggiorna:
        nuovo = {k: en.get(k, "") for k in sorted(codice)}
        with open(FILE_EN, "w", encoding="utf-8", newline="\n") as f:
            json.dump(nuovo, f, ensure_ascii=False, indent=1)
            f.write("\n")
        print(f"lingua_en.json aggiornato ({len(nuovo)} voci).")
    return 1 if diversi or mancanti else 0


if __name__ == "__main__":
    sys.exit(main())
