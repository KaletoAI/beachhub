import re
import uuid
from datetime import date, time
from decimal import Decimal, InvalidOperation
from typing import TypeVar

from sqlalchemy.exc import DataError, IntegrityError

T = TypeVar("T")


def pflicht(wert: T | None, name: str) -> T:
    if wert is None:
        raise ValueError(f"{name} fehlt")
    return wert


def fehlertext(e: BaseException, fachtexte: dict[str, str] | None = None) -> str:
    """Wandelt eine der Admin-Formular-Ausnahmen (Fachfehler, ValueError, IntegrityError)
    in einen für den Admin lesbaren deutschen Text.

    `fachtexte` bildet Fachfehler-Codes (str(e)) auf spezifische deutsche Texte ab und kann
    die generischen IntegrityError-Meldungen über die Schlüssel "unique" bzw. "integrity"
    überschreiben (z. B. eine passendere Meldung bei doppelter E-Mail-Adresse).
    """
    fachtexte = fachtexte or {}
    if isinstance(e, IntegrityError):
        orig = str(getattr(e, "orig", "")).lower()
        if "unique" in orig:
            return fachtexte.get("unique", "Name/Datum ist bereits vergeben")
        return fachtexte.get(
            "integrity", "Eintrag existiert bereits oder verweist auf einen ungültigen Datensatz"
        )
    if isinstance(e, DataError):
        # Zu lange Texte oder zu große Beträge; die Datenbankmeldung hilft dem Betreiber nicht.
        return "Eine Eingabe ist zu lang oder zu groß"
    text = str(e)
    return fachtexte.get(text, text)


def t_zeit(v: str | None) -> time | None:
    v = (v or "").strip()
    if not v:
        return None
    try:
        h, m = v.split(":")
        return time(int(h), int(m))
    except ValueError as e:
        raise ValueError("Uhrzeit bitte als HH:MM angeben") from e


def t_datum(v: str | None) -> date | None:
    v = (v or "").strip()
    if not v:
        return None
    try:
        return date.fromisoformat(v)
    except ValueError as e:
        raise ValueError("Datum bitte als JJJJ-MM-TT angeben") from e


def t_int(v: str | None) -> int | None:
    v = (v or "").strip()
    if not v:
        return None
    try:
        return int(v)
    except ValueError as e:
        raise ValueError("Bitte eine ganze Zahl angeben") from e


def t_uuid(v: str | None) -> uuid.UUID | None:
    v = (v or "").strip()
    if not v:
        return None
    try:
        return uuid.UUID(v)
    except ValueError as e:
        raise ValueError("Ungültige Auswahl") from e


def t_betrag(v: str | None, name: str = "Betrag") -> Decimal | None:
    """Betrag in deutscher Schreibweise: Komma als Dezimalzeichen, Punkte als Tausendertrenner
    ("1.000" sind tausend). Ein Punkt mit ein oder zwei Nachkommastellen gilt als Dezimalpunkt."""
    v = (v or "").strip()
    if not v:
        return None
    if "," in v or re.fullmatch(r"[+-]?\d{1,3}(\.\d{3})+", v):
        v = v.replace(".", "").replace(",", ".")
    try:
        betrag = Decimal(v)
    except InvalidOperation as e:
        raise ValueError(f"{name} ungültig") from e
    if not betrag.is_finite():
        raise ValueError(f"{name} ungültig")
    gerundet = betrag.quantize(Decimal("0.01"))
    if gerundet != betrag:
        raise ValueError(f"{name} bitte mit höchstens zwei Nachkommastellen angeben")
    return gerundet


def t_fenster(v: str | None) -> list[tuple[str, str]]:
    """'19:00-21:00, 21:00-23:00' → normalisierte Paare; Ende 00:00 heißt Mitternacht."""
    hinweis = "Zeitfenster bitte als HH:MM-HH:MM angeben, mehrere durch Komma getrennt"
    out = []
    for teil in (v or "").split(","):
        teil = teil.strip()
        if not teil:
            continue
        try:
            a, b = teil.replace("–", "-").split("-")
            von, bis = t_zeit(a), t_zeit(b)
        except ValueError as e:
            raise ValueError(hinweis) from e
        if von is None or bis is None:
            raise ValueError(hinweis)
        if bis != time(0, 0) and bis <= von:
            raise ValueError("Ein Zeitfenster muss nach seinem Beginn enden")
        out.append((f"{von:%H:%M}", f"{bis:%H:%M}"))
    return out
