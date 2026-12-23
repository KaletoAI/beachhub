import logging
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any

from beachhub_shared.zeit import BERLIN, kombiniere
from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.orm import Session

from beachhub_core import auth, clock
from beachhub_core.database import get_db
from beachhub_core.models import (
    AdminUser,
    Buchung,
    Dauerbuchung,
    Feld,
    Kunde,
    Rechnung,
    RechnungPosition,
    Sperre,
    Storno,
)
from beachhub_core.routes._form import fehlertext, pflicht, t_betrag, t_datum, t_zeit
from beachhub_core.services import (
    belegung,
    benachrichtigung,
    buchungen,
    dauerbuchungen,
    gutschein_sperren,
    konfiguration,
    kundengruppen,
    pin,
    rechnungen,
    slots_db,
    sperren,
    storno,
)
from beachhub_core.services.buchungen import BuchungsFehler
from beachhub_core.services.dauerbuchungen import DauerbuchungsFehler
from beachhub_core.services.rechnungen import RechnungsFehler
from beachhub_core.services.sperren import SperrenFehler
from beachhub_core.services.storno import StornoFehler
from beachhub_core.templating import mit_flash, render

router = APIRouter()
logger = logging.getLogger(__name__)

GRUND = {
    "kein_rechnungskunde": "Abos gibt es nur für Rechnungskunden – bitte „als Rechnungskunde "
    "markieren“ ankreuzen",
    "mitgliedschaft_zu_kurz": "Die Mitgliedschaft des Kunden reicht nicht bis zum letzten "
    "Termin. Bitte zuerst auf der Kundenseite verlängern.",
    "belegt": "Zeitraum ist belegt",
    "ausserhalb_betriebszeit": "Zeitraum passt nicht zu Raster oder Betriebszeit",
    "ausserhalb_fenster": "Außerhalb des Buchungsfensters",
    "kein_tarif": "Kein Tarif hinterlegt",
    "kunde_unbekannt": "Kunde unbekannt",
    "zahlungsart_unbekannt": "Zahlungsart unbekannt",
    "feld_inaktiv": "Feld inaktiv",
    "vergangenheit": "Zeitpunkt liegt in der Vergangenheit",
    "zu_spaet": "Buchung hat bereits begonnen",
    "nicht_aktiv": "Buchung ist nicht aktiv",
    "entscheidung_fehlt": "Bitte für jede betroffene Buchung entscheiden",
    "sperre": "Termin kollidiert mit einer Sperre",
    "keine_termine": "Keine Termine im Zeitraum",
    "zeitraum_ungueltig": "Zeitraum ungültig",
    "feld_fehlt": "Bitte mindestens ein Feld oder „Alle Felder“ auswählen",
    "grund_zu_lang": "Der Grund darf höchstens 200 Zeichen lang sein",
    "ueberlappt": "Überlappt mit einer bestehenden Sperre",
    "bereits_berechnet": "Buchung wurde bereits berechnet",
    "bereits_korrigiert": "Rechnungsposition wurde bereits korrigiert",
    "pdf_vorhanden": "Rechnungs-PDF existiert bereits",
    "nicht_offen": "Rechnung ist nicht offen",
}

# Alle vom Admin-Formular her erwartbaren Fehler: Domänenvalidierung der beteiligten Services,
# fehlerhafte/leere Formularwerte (ValueError aus routes._form bzw. uuid.UUID/date.fromisoformat),
# fehlende Formularfelder (KeyError bei form[...]-Zugriffen) sowie DB-Constraint-Verletzungen
# (IntegrityError, z. B. überlappende Zeiträume).
FORM_FEHLER = (
    BuchungsFehler,
    SperrenFehler,
    DauerbuchungsFehler,
    StornoFehler,
    RechnungsFehler,
    ValueError,
    KeyError,
    IntegrityError,
    DataError,
    gutschein_sperren.GutscheinVorbereitungWiederholen,
)


def _lokal(v: str) -> datetime:
    """'JJJJ-MM-TTTHH:MM' (lokal) → UTC-aware."""
    naiv = datetime.fromisoformat(v)
    return kombiniere(naiv.date(), naiv.time())


# Ohne Auswahl zeigt der Wochenplan so viele Felder nebeneinander bzw. untereinander.
STANDARD_FELDER = 5


def _woche_url(db: Session, feld_id: uuid.UUID, tag: datetime) -> str:
    """Zurück zur Woche; das Feld wird nur genannt, wenn es nicht ohnehin angezeigt wird."""
    lokal = tag.astimezone(BERLIN).date()
    montag = lokal - timedelta(days=lokal.weekday())
    if feld_id in {f.id for f in _aktive_felder(db)[:STANDARD_FELDER]}:
        return f"/admin/belegung?woche={montag.isoformat()}"
    return f"/admin/belegung?feld={feld_id}&woche={montag.isoformat()}"


def _iso_lokal(dt: datetime) -> str:
    """UTC-aware datetime → 'JJJJ-MM-TTTHH:MM' lokal (Gegenstück zu `_lokal`)."""
    return dt.astimezone(BERLIN).strftime("%Y-%m-%dT%H:%M")


def _aktive_felder(db: Session) -> list[Feld]:
    return list(
        db.scalars(select(Feld).where(Feld.aktiv.is_(True)).order_by(Feld.reihenfolge)).all()
    )


def _kunden_liste(db: Session) -> list[Kunde]:
    return list(
        db.scalars(select(Kunde).where(Kunde.anonymisiert_am.is_(None)).order_by(Kunde.name)).all()
    )


def _satz(db: Session, roh: str) -> Decimal:
    """Steuersatz aus dem Buchungsformular; leer heißt Vorgabe für Betreiberbuchungen."""
    satz = t_betrag(roh, "Steuersatz")
    if satz is None:
        satz = Decimal(konfiguration.hole(db, "event_ust_satz"))
    if not satz.is_finite() or not Decimal("0") <= satz < Decimal("100"):
        raise ValueError("Steuersatz ungültig")
    return satz


# ---- Woche ----
def _belege_der_buchungen(db: Session, buchung_ids: list[uuid.UUID]) -> list[uuid.UUID]:
    """Korrekturbelege, die beim Stornieren dieser Buchungen entstanden sind."""
    if not buchung_ids:
        return []
    return benachrichtigung.belege_der_buchungen(db, buchung_ids)


@router.get("/belegung", response_class=HTMLResponse)
def woche(
    request: Request,
    feld: Annotated[list[str] | None, Query()] = None,
    woche: str = "",
    admin: AdminUser = Depends(auth.aktueller_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Wochenplan der angehakten Felder; ohne gültige Auswahl die ersten `STANDARD_FELDER`."""
    felder = _aktive_felder(db)
    if not felder:
        return render(
            request, "belegung/woche.html", admin=admin, felder=[], plaene=[], montag=None
        )
    gewaehlt = set(feld or [])
    auswahl = [f for f in felder if str(f.id) in gewaehlt]
    explizit = bool(auswahl)
    if not auswahl:
        auswahl = felder[:STANDARD_FELDER]
    heute = clock.today(db)
    try:
        montag = t_datum(woche) or heute
    except ValueError:
        montag = heute
    montag -= timedelta(days=montag.weekday())
    return render(
        request,
        "belegung/woche.html",
        admin=admin,
        felder=felder,
        auswahl={f.id for f in auswahl},
        auswahl_query="".join(f"feld={f.id}&" for f in auswahl) if explizit else "",
        plaene=[(f, belegung.wochenplan(db, f, montag)) for f in auswahl],
        montag=montag,
        vorher=montag - timedelta(days=7),
        nachher=montag + timedelta(days=7),
        sonntag=montag + timedelta(days=6),
        heute=heute,
        jetzt=clock.now(db),
        iso_lokal=_iso_lokal,
    )


# ---- Buchungen ----
@router.get("/belegung/buchung/neu", response_class=HTMLResponse, response_model=None)
def buchung_neu(
    request: Request,
    feld: str = "",
    beginn: str = "",
    admin: AdminUser = Depends(auth.aktueller_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    # Die Seite setzt einen gewählten Slot voraus. Ohne ihn – aufgerufen über ein Lesezeichen
    # oder einen alten Link – soll der Betreiber im Belegungsplan landen und nicht auf einer
    # technischen Fehlerseite: Der Plan ist das Werkzeug, mit dem man den Slot auswählt.
    if not feld or not beginn:
        return mit_flash(
            RedirectResponse("/admin/belegung", status_code=303),
            "Bitte im Belegungsplan auf den freien Zeitraum klicken, den Sie buchen möchten.",
            "ok",
        )
    try:
        f = db.get(Feld, uuid.UUID(feld))
        start = _lokal(beginn) if f is not None else None
    except ValueError:
        f = start = None
    if f is None or start is None:
        return mit_flash(
            RedirectResponse("/admin/belegung", status_code=303), "Feld nicht gefunden", "fehler"
        )
    tages = slots_db.tages_slots(db, f, start.astimezone(BERLIN).date())
    enden = []
    for s in tages:
        if s.beginn >= start and (not enden or s.beginn == enden[-1]):
            enden.append(s.ende)
    return render(
        request,
        "belegung/buchung_neu.html",
        ust_vorgabe=konfiguration.hole(db, "event_ust_satz"),
        admin=admin,
        feld=f,
        beginn=start,
        beginn_roh=beginn,
        enden=enden,
        kunden=_kunden_liste(db),
        iso_lokal=_iso_lokal,
    )


@router.post("/belegung/buchung", response_model=None)
def buchung_anlegen(
    request: Request,
    feld_id: str = Form(...),
    kunde_id: str = Form(...),
    beginn: str = Form(...),
    ende: str = Form(...),
    ust_satz: str = Form(""),
    admin: AdminUser = Depends(auth.nur_admin_rolle),
    db: Session = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    r = None
    try:
        b = buchungen.lege_an(
            db,
            feld_id=uuid.UUID(feld_id),
            kunde_id=uuid.UUID(kunde_id),
            beginn=_lokal(beginn),
            ende=_lokal(ende),
            quelle="admin",
            admin_user_id=admin.id,
            zahlungsart="manuell",
            ust_satz=_satz(db, ust_satz),
        )
        # Betreiberbuchungen werden nicht online bezahlt: sofort eine offene Rechnung (A-ZAHL-1).
        r = rechnungen.erzeuge_einzelrechnung(db, b, status="offen", admin_user_id=admin.id)
        db.commit()
    except FORM_FEHLER as e:
        db.rollback()
        return mit_flash(
            RedirectResponse(
                f"/admin/belegung/buchung/neu?feld={feld_id}&beginn={beginn}", status_code=303
            ),
            fehlertext(e, GRUND),
            "fehler",
        )
    benachrichtigung.buchung_bestaetigt(db, b)
    if r is not None:
        # Isoliert Fehler (volle Platte, SMTP) und alarmiert den Betreiber: Die Buchung steht
        # bereits, eine Fehlerseite würde nur zum zweiten Versuch verleiten.
        benachrichtigung.belege_versenden(db, [r.id])
    return mit_flash(
        RedirectResponse(_woche_url(db, b.feld_id, b.beginn), status_code=303), "Buchung angelegt"
    )


def _buchung_ctx(db: Session, b: Buchung) -> dict[str, Any]:
    position = db.get(RechnungPosition, b.rechnung_position_id) if b.rechnung_position_id else None
    frist_ende = b.beginn - timedelta(hours=konfiguration.hole(db, "storno_frist_stunden"))
    return {
        "frist_ende": frist_ende,
        "reserviert": b.status == Buchung.RESERVIERT,
        "auto_kostenfrei": b.status == Buchung.RESERVIERT or clock.now(db) <= frist_ende,
        "b": b,
        "pin": pin.entschluessele(b.pin_verschluesselt) if b.pin_verschluesselt else None,
        "position": position,
        "zurueck": _woche_url(db, b.feld_id, b.beginn),
    }


@router.get("/belegung/buchung/{buchung_id}", response_class=HTMLResponse)
def buchung_detail(
    request: Request,
    buchung_id: uuid.UUID,
    admin: AdminUser = Depends(auth.aktueller_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    b = db.get(Buchung, buchung_id)
    if b is None:
        return mit_flash(
            RedirectResponse("/admin/belegung", status_code=303), "Buchung nicht gefunden", "fehler"
        )  # type: ignore[return-value]
    return render(request, "belegung/buchung.html", admin=admin, **_buchung_ctx(db, b))


@router.post("/belegung/buchung/{buchung_id}/storno", response_model=None)
def buchung_storno(
    request: Request,
    buchung_id: uuid.UUID,
    grund: str = Form(""),
    kostenfrei: str = Form("auto"),
    admin: AdminUser = Depends(auth.nur_admin_rolle),
    db: Session = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    b = db.get(Buchung, buchung_id)
    if b is None:
        return mit_flash(
            RedirectResponse("/admin/belegung", status_code=303), "Buchung nicht gefunden", "fehler"
        )

    def vorgang() -> Storno:
        frisch = db.get(Buchung, buchung_id)
        if frisch is None:
            raise ValueError("Buchung nicht gefunden")
        return storno.storniere(
            db,
            frisch,
            durch="betreiber",
            admin_user_id=admin.id,
            grund=grund,
            kostenfrei={"ja": True, "nein": False}.get(kostenfrei),
        )

    try:
        s = gutschein_sperren.fuehre_transaktion_aus(db, vorgang)
    except FORM_FEHLER as e:
        db.rollback()
        return render(
            request,
            "belegung/buchung.html",
            admin=admin,
            fehler=fehlertext(e, GRUND),
            **_buchung_ctx(db, b),
        )
    benachrichtigung.storno_nachlauf(db, s)
    return mit_flash(
        RedirectResponse(f"/admin/belegung/buchung/{b.id}", status_code=303), "Storniert"
    )


@router.post("/belegung/buchung/{buchung_id}/kulanz", response_model=None)
def buchung_kulanz(
    request: Request,
    buchung_id: uuid.UUID,
    grund: str = Form(...),
    admin: AdminUser = Depends(auth.nur_admin_rolle),
    db: Session = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    b = db.get(Buchung, buchung_id)
    if b is None:
        return mit_flash(
            RedirectResponse("/admin/belegung", status_code=303), "Buchung nicht gefunden", "fehler"
        )

    def vorgang() -> bool:
        frisch = db.get(Buchung, buchung_id)
        if frisch is None:
            raise ValueError("Buchung nicht gefunden")
        if frisch.storno is None:
            raise ValueError("Kein Storno vorhanden")
        war_kostenfrei = frisch.storno.kostenfrei
        storno.kulanz(db, frisch.storno, admin_user_id=admin.id, grund=grund)
        return war_kostenfrei

    try:
        war_kostenfrei = gutschein_sperren.fuehre_transaktion_aus(db, vorgang)
    except FORM_FEHLER as e:
        db.rollback()
        return render(
            request,
            "belegung/buchung.html",
            admin=admin,
            fehler=fehlertext(e, GRUND),
            **_buchung_ctx(db, b),
        )
    if not war_kostenfrei:
        benachrichtigung.rueckabwicklung_hinweise(db, [b.id])
        benachrichtigung.belege_versenden(db, _belege_der_buchungen(db, [b.id]))
    return mit_flash(
        RedirectResponse(f"/admin/belegung/buchung/{b.id}", status_code=303), "Kulanz gebucht"
    )


# ---- Sperren ----
@router.get("/belegung/sperre/neu", response_class=HTMLResponse)
def sperre_neu(
    request: Request,
    beginn: str = "",
    ende: str = "",
    admin: AdminUser = Depends(auth.aktueller_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    return render(
        request,
        "belegung/sperre_neu.html",
        admin=admin,
        felder=_aktive_felder(db),
        betroffen=[],
        werte={"beginn": beginn, "ende": ende},
    )


@router.post("/belegung/sperre", response_model=None)
async def sperre_anlegen(
    request: Request,
    admin: AdminUser = Depends(auth.nur_admin_rolle),
    db: Session = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    form = await request.form()
    feld_ids: list[uuid.UUID] | None = None
    beginn = ende = None
    try:
        alle = str(form.get("alle_felder", "")) == "1"
        feld_ids = None if alle else [uuid.UUID(str(v)) for v in form.getlist("feld_ids")]
        beginn = _lokal(str(pflicht(form.get("beginn") or None, "Beginn")))
        ende = _lokal(str(pflicht(form.get("ende") or None, "Ende")))
        grund = str(form.get("grund", "")).strip()
        entscheidungen = {
            uuid.UUID(k.removeprefix("entscheidung_")): str(v)
            for k, v in form.items()
            if k.startswith("entscheidung_")
        }

        def sperre_vorgang() -> list[uuid.UUID]:
            stornos: list[Storno] = []
            sperren.lege_an(
                db,
                feld_ids=feld_ids,
                beginn=beginn,
                ende=ende,
                grund=grund,
                admin_user_id=admin.id,
                entscheidungen=entscheidungen,
                stornos=stornos,
            )
            return [s.id for s in stornos]

        storno_ids = gutschein_sperren.fuehre_transaktion_aus(db, sperre_vorgang)
    except FORM_FEHLER as e:
        db.rollback()
        betroffen = (
            sperren.betroffene_buchungen(db, feld_ids=feld_ids, beginn=beginn, ende=ende)
            if beginn is not None and ende is not None
            else []
        )
        return render(
            request,
            "belegung/sperre_neu.html",
            admin=admin,
            felder=_aktive_felder(db),
            betroffen=betroffen,
            werte={**dict(form), "feld_ids": form.getlist("feld_ids")},
            fehler=fehlertext(e, GRUND),
        )
    benachrichtigung.stornos_versenden(db, storno_ids)
    ziel_feld = (
        feld_ids[0] if feld_ids else db.scalars(select(Feld.id).order_by(Feld.reihenfolge)).first()
    )
    if ziel_feld is None:
        return mit_flash(RedirectResponse("/admin/belegung", status_code=303), "Sperre angelegt")
    return mit_flash(
        RedirectResponse(_woche_url(db, ziel_feld, beginn), status_code=303), "Sperre angelegt"
    )


@router.post("/belegung/sperre/{sperre_id}/loeschen", response_model=None)
def sperre_loeschen(
    sperre_id: uuid.UUID,
    admin: AdminUser = Depends(auth.nur_admin_rolle),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    s = db.get(Sperre, sperre_id)
    ziel = "/admin/belegung"
    if s is not None:
        # In der Woche bleiben, in der die Sperre stand.
        feld_id = s.feld_id or db.scalars(select(Feld.id).order_by(Feld.reihenfolge)).first()
        if feld_id is not None:
            ziel = _woche_url(db, feld_id, s.beginn)
        try:
            sperren.loesche(db, s, admin_user_id=admin.id)
            db.commit()
        except FORM_FEHLER as e:
            db.rollback()
            return mit_flash(
                RedirectResponse(ziel, status_code=303), fehlertext(e, GRUND), "fehler"
            )
    return mit_flash(RedirectResponse(ziel, status_code=303), "Sperre gelöscht")


# ---- Dauerbuchungen ----
def _dauer_args(form: Any) -> dict[str, Any]:
    """Wandelt die rohen Formularwerte in die Argumente von `dauerbuchungen.plane`/`lege_an`.

    Fehlende Pflichtfelder (leer oder ganz abwesend) werden über `pflicht` in einen
    lesbaren ValueError verwandelt, statt als KeyError durchzuschlagen.
    """
    kunde_id = pflicht(form.get("kunde_id") or None, "Kunde")
    feld_id = pflicht(form.get("feld_id") or None, "Feld")
    wochentag = pflicht(form.get("wochentag") or None, "Wochentag")
    start = pflicht(form.get("start") or None, "Startzeit")
    ende = pflicht(form.get("ende") or None, "Endzeit")
    gueltig_von = pflicht(form.get("gueltig_von") or None, "Gültig von")
    gueltig_bis = pflicht(form.get("gueltig_bis") or None, "Gültig bis")
    return dict(
        kunde_id=uuid.UUID(str(kunde_id)),
        feld_id=uuid.UUID(str(feld_id)),
        wochentag=int(str(wochentag)),
        start=t_zeit(str(start)),
        ende=t_zeit(str(ende)),
        gueltig_von=t_datum(str(gueltig_von)),
        gueltig_bis=t_datum(str(gueltig_bis)),
    )


def _dauer_formular_ctx(
    db: Session, *, termine: Any, werte: dict[str, Any], fehler: str | None = None
) -> dict[str, Any]:
    try:
        kunde = db.get(Kunde, uuid.UUID(str(werte.get("kunde_id", ""))))
    except ValueError:
        kunde = None
    verbleibende = [t for t in (termine or []) if f"auslassen_{t.datum.isoformat()}" not in werte]
    mitglied_fehlt = bool(
        verbleibende
        and kunde is not None
        and konfiguration.hole(db, "abo_nur_mitglieder")
        and not kundengruppen.ist_mitglied_am(kunde, verbleibende[-1].datum)
    )
    ctx: dict[str, Any] = {
        "termine": termine,
        "werte": werte,
        "kunden": _kunden_liste(db),
        "felder": _aktive_felder(db),
        "kunde": kunde,
        "mitglied_fehlt": mitglied_fehlt,
    }
    if fehler is not None:
        ctx["fehler"] = fehler
    return ctx


@router.get("/belegung/dauer", response_class=HTMLResponse)
def dauer_liste(
    request: Request,
    admin: AdminUser = Depends(auth.aktueller_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Alle Dauerbuchungen: laufende zuerst, damit Beenden und Saisonrechnung auffindbar sind."""
    heute = clock.today(db)
    alle = db.scalars(
        select(Dauerbuchung).join(Kunde, Kunde.id == Dauerbuchung.kunde_id).order_by(Kunde.name)
    ).all()
    laufend = [d for d in alle if d.beendet_am is None and d.gueltig_bis >= heute]
    return render(
        request,
        "belegung/dauer_liste.html",
        admin=admin,
        laufend=laufend,
        vergangen=[d for d in alle if d not in laufend],
    )


@router.get("/belegung/dauer/neu", response_class=HTMLResponse)
def dauer_neu(
    request: Request,
    admin: AdminUser = Depends(auth.aktueller_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    return render(
        request,
        "belegung/dauer_neu.html",
        admin=admin,
        **_dauer_formular_ctx(db, termine=None, werte={}),
    )


@router.post("/belegung/dauer/planen", response_class=HTMLResponse)
async def dauer_planen(
    request: Request,
    admin: AdminUser = Depends(auth.nur_admin_rolle),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    form = await request.form()
    try:
        args = _dauer_args(form)
    except FORM_FEHLER as e:
        return render(
            request,
            "belegung/dauer_neu.html",
            admin=admin,
            **_dauer_formular_ctx(db, termine=None, werte=dict(form), fehler=fehlertext(e, GRUND)),
        )
    try:
        termine = dauerbuchungen.plane(db, **args)
    except FORM_FEHLER as e:
        return render(
            request,
            "belegung/dauer_neu.html",
            admin=admin,
            **_dauer_formular_ctx(db, termine=None, werte=dict(form), fehler=fehlertext(e, GRUND)),
        )
    return render(
        request,
        "belegung/dauer_neu.html",
        admin=admin,
        **_dauer_formular_ctx(db, termine=termine, werte=dict(form)),
    )


@router.post("/belegung/dauer", response_model=None)
async def dauer_anlegen(
    request: Request,
    admin: AdminUser = Depends(auth.nur_admin_rolle),
    db: Session = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    form = await request.form()
    try:
        args = _dauer_args(form)
    except FORM_FEHLER as e:
        return render(
            request,
            "belegung/dauer_neu.html",
            admin=admin,
            **_dauer_formular_ctx(db, termine=None, werte=dict(form), fehler=fehlertext(e, GRUND)),
        )
    try:
        auslassen = {
            date.fromisoformat(k.removeprefix("auslassen_"))
            for k in form
            if k.startswith("auslassen_")
        }
        entscheidungen = {
            uuid.UUID(k.removeprefix("entscheidung_")): str(v)
            for k, v in form.items()
            if k.startswith("entscheidung_")
        }

        def dauer_vorgang() -> tuple[Dauerbuchung, list[uuid.UUID]]:
            stornos: list[Storno] = []
            d = dauerbuchungen.lege_an(
                db,
                **args,
                admin_user_id=admin.id,
                auslassen=auslassen,
                entscheidungen=entscheidungen,
                rechnungskunde_setzen=form.get("rechnungskunde_setzen") == "1",
                stornos=stornos,
            )
            return d, [s.id for s in stornos]

        d, storno_ids = gutschein_sperren.fuehre_transaktion_aus(db, dauer_vorgang)
    except FORM_FEHLER as e:
        db.rollback()
        try:
            termine = dauerbuchungen.plane(db, **args)
        except FORM_FEHLER:
            return mit_flash(
                RedirectResponse("/admin/belegung/dauer/neu", status_code=303),
                fehlertext(e, GRUND),
                "fehler",
            )
        return render(
            request,
            "belegung/dauer_neu.html",
            admin=admin,
            **_dauer_formular_ctx(
                db,
                termine=termine,
                werte=dict(form),
                fehler=fehlertext(e, GRUND),
            ),
        )
    saison = db.scalars(select(Rechnung.id).where(Rechnung.dauerbuchung_id == d.id)).all()
    dauer_id = d.id
    try:
        benachrichtigung.dauerbuchung_angelegt(db, d)
    except Exception:
        logger.exception("Bestätigung für Dauerbuchung %s nicht versandt", dauer_id)
        db.rollback()
        try:
            benachrichtigung.betreiber_alarm(
                "Dauerbuchung nicht bestätigt",
                f"Die Bestätigung für Dauerbuchung {dauer_id} konnte nicht versandt werden. "
                "Details im Log des Hauptsystems.",
            )
        except Exception:
            logger.exception("Betreiber-Alarm für Dauerbuchung %s fehlgeschlagen", dauer_id)
    benachrichtigung.belege_versenden(db, saison)
    benachrichtigung.stornos_versenden(db, storno_ids)
    return mit_flash(
        RedirectResponse(f"/admin/belegung/dauer/{dauer_id}", status_code=303),
        "Dauerbuchung angelegt",
    )


@router.get("/belegung/dauer/{dauer_id}", response_class=HTMLResponse)
def dauer_detail(
    request: Request,
    dauer_id: uuid.UUID,
    admin: AdminUser = Depends(auth.aktueller_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    d = db.get(Dauerbuchung, dauer_id)
    if d is None:
        return mit_flash(
            RedirectResponse("/admin/belegung", status_code=303), "Nicht gefunden", "fehler"
        )  # type: ignore[return-value]
    saison = db.scalar(
        select(Rechnung)
        .where(Rechnung.dauerbuchung_id == d.id, Rechnung.art == "saison")
        .order_by(Rechnung.created_at.desc(), Rechnung.nummer.desc())
        .limit(1)
    )
    aktive_rechnung = db.scalar(
        select(Rechnung.id).where(
            Rechnung.dauerbuchung_id == d.id,
            Rechnung.art == "saison",
            Rechnung.status != "storniert",
        )
    )
    rechnung_erstellbar = aktive_rechnung is None and any(
        rechnungen.saison_abrechenbar(b) for b in d.buchungen
    )
    return render(
        request,
        "belegung/dauer.html",
        admin=admin,
        d=d,
        pin=pin.entschluessele(d.pin_verschluesselt),
        saison=saison,
        offen=rechnungen.offener_betrag(db, saison) if saison else None,
        rechnung_erstellbar=rechnung_erstellbar,
        freie_absagen=storno.freie_absagen_rest(db, d),
        freie_absagen_max=konfiguration.hole(db, "abo_freie_absagen"),
    )


@router.post("/belegung/dauer/{dauer_id}/rechnung", response_model=None)
def dauer_rechnung(
    dauer_id: uuid.UUID,
    admin: AdminUser = Depends(auth.nur_admin_rolle),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    d = db.get(Dauerbuchung, dauer_id)
    if d is None:
        return mit_flash(
            RedirectResponse("/admin/belegung", status_code=303), "Nicht gefunden", "fehler"
        )
    try:
        r = rechnungen.erzeuge_saisonrechnung(db, d, admin_user_id=admin.id)
        beleg_id = r.id
        db.commit()
    except FORM_FEHLER as e:
        db.rollback()
        return mit_flash(
            RedirectResponse(f"/admin/belegung/dauer/{dauer_id}", status_code=303),
            fehlertext(e, GRUND),
            "fehler",
        )
    benachrichtigung.belege_versenden(db, [beleg_id])
    return mit_flash(
        RedirectResponse(f"/admin/belegung/dauer/{dauer_id}", status_code=303),
        "Saisonrechnung erstellt",
    )


@router.post("/belegung/dauer/{dauer_id}/beenden", response_model=None)
def dauer_beenden(
    dauer_id: uuid.UUID,
    ab: str = Form(...),
    admin: AdminUser = Depends(auth.nur_admin_rolle),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    d = db.get(Dauerbuchung, dauer_id)
    if d is None:
        return mit_flash(
            RedirectResponse("/admin/belegung", status_code=303), "Nicht gefunden", "fehler"
        )

    def vorgang() -> tuple[list[uuid.UUID], list[uuid.UUID]]:
        frisch = db.get(Dauerbuchung, dauer_id)
        if frisch is None:
            raise ValueError("Dauerbuchung nicht gefunden")
        stornos: list[Storno] = []
        belege = dauerbuchungen.beende(
            db, frisch, ab=date.fromisoformat(ab), admin_user_id=admin.id, stornos=stornos
        )
        return [s.id for s in stornos], [b.id for b in belege]

    try:
        storno_ids, beleg_ids = gutschein_sperren.fuehre_transaktion_aus(db, vorgang)
    except FORM_FEHLER as e:
        db.rollback()
        return mit_flash(
            RedirectResponse(f"/admin/belegung/dauer/{d.id}", status_code=303),
            fehlertext(e, GRUND),
            "fehler",
        )
    benachrichtigung.stornos_versenden(db, storno_ids, belege=beleg_ids)
    return mit_flash(
        RedirectResponse(f"/admin/belegung/dauer/{dauer_id}", status_code=303),
        "Dauerbuchung beendet",
    )
