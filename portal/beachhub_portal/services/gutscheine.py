"""Gutscheine im Portal: Angebot anzeigen und Codeeingaben aufbereiten (A-GUT-1a, A-GUT-7).

Ob ein Code gilt und was er deckt, entscheidet allein das Hauptsystem in der Buchung."""

import re
from decimal import Decimal

from beachhub_shared.lesestand import GutscheinAngebot, KontoInhalt, TarifeInhalt

# Grenzen aus dem Kanalvertrag (kanal.BuchungAnfragen.gutschein_codes).
MAX_CODES = 10
MAX_CODE_LAENGE = 40


def preis(angebot: GutscheinAngebot, inhalt: KontoInhalt) -> Decimal:
    """Preis eines Einheitsgutscheins: Es gilt die Gruppe des Käufers am Kauftag."""
    if inhalt.mitgliedschaft == "mitglied":
        return angebot.preis_mitglied
    return angebot.preis_nichtmitglied


def wird_verkauft(t: TarifeInhalt | None, inhalt: KontoInhalt | None) -> bool:
    """Für Angemeldete die ausdrückliche Berechtigung, für Gäste: Gibt es ein Angebot?"""
    if t is None or t.gutschein_angebot is None:
        return False
    if inhalt is not None:
        return inhalt.gutschein_kauf
    a = t.gutschein_angebot
    if a.modell == "wert":
        return bool(a.betraege)
    return a.preis_mitglied > 0 or a.preis_nichtmitglied > 0


def lese_codes(eingabe: str, gewaehlt: list[str]) -> list[str] | None:
    """Codes aus Auswahl und Textfeld in einheitlicher Schreibweise, ohne Doppelte. Getrennt
    wird an Komma, Semikolon und Zeilenende; Leerzeichen dürfen im Code stehen. None, wenn die
    Eingabe die Grenzen des Kanalvertrags sprengt."""
    codes: list[str] = []
    for teil in [*gewaehlt, *re.split(r"[,;\r\n]+", eingabe)]:
        code = "".join(z for z in teil if z != "-" and not z.isspace()).upper()
        if not code:
            continue
        if len(code) > MAX_CODE_LAENGE or not code.isprintable():
            return None
        if code not in codes:
            codes.append(code)
    return codes if len(codes) <= MAX_CODES else None
