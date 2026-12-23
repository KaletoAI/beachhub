from datetime import date, datetime, time
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import jinja2
from beachhub_shared.zeit import lokal
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, URLSafeTimedSerializer
from markupsafe import Markup

from beachhub_core import clock, navigation
from beachhub_core.config import settings
from beachhub_core.database import SessionLocal
from beachhub_core.models import AdminUser
from beachhub_core.services.gutschein_codes import anzeige

templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))
# Nur .html/.htm automatisch escapen – die reinen Text-Mailvorlagen (.txt) sollen Sonderzeichen
# wie "&" oder Anführungszeichen unverändert ausgeben.
templates.env.autoescape = jinja2.select_autoescape(
    enabled_extensions=("html", "htm"), default_for_string=False, default=False
)
_WT = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
_flash = URLSafeTimedSerializer(settings.secret_key, salt="flash")


def euro(v: Decimal | None) -> str:
    return (
        "–"
        if v is None
        else f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") + " €"
    )


def f_lokal(v: datetime) -> str:
    lv = lokal(v)
    return f"{_WT[lv.weekday()]} {lv:%d.%m.%Y %H:%M}"


def f_datum(v: date | datetime) -> str:
    return (lokal(v) if isinstance(v, datetime) else v).strftime("%d.%m.%Y")


def f_uhrzeit(v: time | datetime) -> str:
    return (lokal(v) if isinstance(v, datetime) else v).strftime("%H:%M")


def prozent(v: Decimal) -> str:
    """Decimal("19.00") -> "19 %", Decimal("7.50") -> "7,5 %" (ohne unnötige Nullen)."""
    text = format(v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP).normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{text.replace('.', ',')} %"


def wert(v: Any) -> str:
    """Ein Konfigurationswert, wie er im Eingabefeld stehen soll: Dezimalzahlen deutsch
    mit Komma und ohne überflüssige Nullen, alles andere unverändert."""
    if isinstance(v, Decimal):
        text = format(v.normalize(), "f")
        return text.replace(".", ",")
    return str(v)


# Gespeicherte Kennungen → Wörter, die der Betreiber liest. Unbekanntes bleibt lesbar stehen.
BEZEICHNUNGEN: dict[str, str] = {
    "bestaetigt": "bestätigt",
    "durchgefuehrt": "durchgeführt",
    "nicht_erschienen": "nicht erschienen",
    "teilweise_eingeloest": "teilweise eingelöst",
    "eingeloest": "eingelöst",
    "rueckgaengig": "rückgängig",
    "manuell": "manuell",
    "online": "online bezahlt",
    "saison": "Saisonrechnung",
    "einzel": "Einzelrechnung",
    "storno": "Stornorechnung",
    "gutschein": "Gutschein",
    "auszahlung": "Auszahlung",
    "verrechnung": "verrechnet",
    "rueckbuchung": "Rückbuchung",
    "ueberzahlung": "Überzahlung",
    "storno_gutschrift": "Gutschrift aus Storno",
    "betreiber": "Betreiber",
    "kunde": "Kunde",
    "admin": "Verwaltung",
    "portal": "Portal",
    "system": "automatisch",
    "ausnahmetag": "Ausnahmetag",
    # Ereignisse der Halle
    "pin_akzeptiert": "Tür mit PIN geöffnet",
    "pin_abgelehnt": "PIN abgelehnt",
    "tastenfeld_fehlversuche": "viele Fehlversuche am Tastenfeld",
    "praesenz_start": "Feld betreten",
    "praesenz_ende": "Feld verlassen",
    "praesenz_ohne_buchung": "Anwesenheit ohne Buchung",
    "tuer_offen_ausserhalb": "Tür offen außerhalb der Zeiten",
    "licht_geschaltet": "Licht geschaltet",
    "heizung_gesetzt": "Heizung eingestellt",
    "ha_nicht_erreichbar": "Home Assistant nicht erreichbar",
    "aktor_fehler": "Gerät reagiert nicht",
    "plan_verworfen": "Plan verworfen",
    "handbetrieb_an": "Handbetrieb an",
    "handbetrieb_aus": "Handbetrieb aus",
    "dienst_gestartet": "Hallendienst gestartet",
    "ist_temperatur": "gemessen",
    "dauer_minuten": "Dauer (Minuten)",
    "buchung_id": "Buchung",
    "feld_id": "Feld",
    "entity": "Gerät",
}
_MARKEN = {
    "bestaetigt": "ja",
    "durchgefuehrt": "ja",
    "bezahlt": "ja",
    "aktiv": "ja",
    "offen": "warn",
    "reserviert": "warn",
    "angefragt": "warn",
    "teilweise_eingeloest": "warn",
    "gesperrt": "schlecht",
    "nicht_erschienen": "schlecht",
}


def bezeichnung(v: str | None) -> str:
    return BEZEICHNUNGEN.get(v or "", (v or "–").replace("_", " "))


def marke(v: str) -> Markup:
    """Status als farbige Marke; die Farbe unterstreicht den Text nur, sie ersetzt ihn nicht."""
    return Markup('<span class="badge {}">{}</span>').format(_MARKEN.get(v, "nein"), bezeichnung(v))


templates.env.filters.update(
    {
        "bezeichnung": bezeichnung,
        "marke": marke,
        "euro": euro,
        "gutscheincode": anzeige,
        "lokal": f_lokal,
        "datum": f_datum,
        "uhrzeit": f_uhrzeit,
        "prozent": prozent,
        "wert": wert,
    }
)
templates.env.globals["wochentage"] = _WT


def render(request: Request, name: str, admin: AdminUser | None = None, **ctx: Any) -> HTMLResponse:
    flash = None
    roh = request.cookies.get("bh_flash")
    if roh:
        try:
            flash = _flash.loads(roh, max_age=60)
        except BadSignature:
            flash = None
    uhr_override = None
    if admin is not None:
        with SessionLocal() as db:
            uhr_override = clock.override(db)
    # Die Navigation kommt aus dem angefragten Pfad, damit jede Seite ihre Unternavigation
    # automatisch mitbringt, ohne sie selbst einzubinden.
    bereich = navigation.bereich_fuer_pfad(request.url.path)
    resp = templates.TemplateResponse(
        request,
        name,
        {
            "admin": admin,
            "csrf_token": getattr(request.state, "csrf", ""),
            "flash": flash,
            "uhr_override": uhr_override,
            "nav_bereiche": navigation.NAVIGATION,
            "nav_bereich": bereich,
            "nav_unterpunkt": (
                navigation.unterpunkt_fuer_pfad(bereich, request.url.path) if bereich else None
            ),
            **ctx,
        },
    )
    if roh:
        resp.delete_cookie("bh_flash", path="/")
    return resp


def mit_flash(response: Any, text: str, art: str = "ok") -> Any:
    response.set_cookie(
        "bh_flash",
        _flash.dumps({"text": text, "art": art}),
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        max_age=60,
        path="/",
    )
    return response
