"""
La lingua dell'interfaccia. I testi restano scritti in italiano nel codice: t() li cerca in
lingua_en.json (testo italiano -> testo inglese) quando il programma è in inglese, e se una
traduzione manca mostra l'italiano. I segnaposto ({n}, {nome}...) si riempiono dopo la traduzione.

La lingua si sceglie nelle Impostazioni (chiave "lingua" del registro: "it", "en", o vuota =
automatica, cioè quella di Windows) e vale dal riavvio. SPOTCUTTER_LINGUA la forza per le prove.
"""
import json
import os
import sys

LINGUE = {"it": "Italiano", "en": "English"}


def lingua_di_windows() -> str:
    """'it' se Windows è in italiano, altrimenti 'en'."""
    try:
        if sys.platform == "win32":
            import ctypes
            return "it" if ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3FF == 0x10 else "en"
        import locale
        return "it" if (locale.getlocale()[0] or "").lower().startswith("it") else "en"
    except Exception:
        return "it"


def scelta_salvata() -> str:
    """La scelta delle Impostazioni: 'it', 'en' o '' (automatica)."""
    try:
        from PySide6.QtCore import QSettings
        v = str(QSettings("SpotCutter", "SpotCutterUltra").value("lingua", "") or "")
        return v if v in LINGUE else ""
    except Exception:
        return ""


def _scegli() -> str:
    forzata = os.environ.get("SPOTCUTTER_LINGUA", "")
    if forzata in LINGUE:
        return forzata
    return scelta_salvata() or lingua_di_windows()


def _carica(lingua: str) -> dict:
    if lingua == "it":
        return {}
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    try:
        with open(os.path.join(base, f"lingua_{lingua}.json"), "r", encoding="utf-8") as f:
            return {k: v for k, v in json.load(f).items() if v}
    except (OSError, ValueError):
        return {}


LINGUA = _scegli()
_TESTI = _carica(LINGUA)


def t(testo: str, **valori) -> str:
    """Il testo nella lingua dell'interfaccia, con i segnaposto riempiti."""
    s = _TESTI.get(testo, testo)
    return s.format(**valori) if valori else s
