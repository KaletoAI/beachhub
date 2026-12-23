from dataclasses import dataclass
from datetime import time, timedelta
from decimal import Decimal

from beachhub_shared.zeit import kombiniere
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from beachhub_core import auth, clock
from beachhub_core.database import get_db
from beachhub_core.models import AdminUser, Buchung, Feld, HallenStatusZeile, Rechnung, Storno
from beachhub_core.services import mitgliedschaft, rechnungen
from beachhub_core.templating import render

router = APIRouter()

WOCHENTAGE = (
    "Montag",
    "Dienstag",
    "Mittwoch",
    "Donnerstag",
    "Freitag",
    "Samstag",
    "Sonntag",
)
OHNE_KONTAKT = timedelta(minutes=60)
STORNOS_TAGE = 30


@dataclass(frozen=True)
class Aufgabe:
    """Etwas, das auf den Betreiber wartet; erscheint nur, wenn es etwas zu tun gibt."""

    anzahl: int
    text: str
    pfad: str
    dringend: bool = False


@router.get("", response_class=HTMLResponse)
def dashboard(
    request: Request,
    admin: AdminUser = Depends(auth.aktueller_admin),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    heute, jetzt = clock.today(db), clock.now(db)
    von, bis = kombiniere(heute, time(0)), kombiniere(heute + timedelta(days=1), time(0))
    buchungen = db.scalars(
        select(Buchung)
        .join(Feld, Feld.id == Buchung.feld_id)
        .where(
            Buchung.status.in_(Buchung.AKTIVE_STATUS), Buchung.beginn >= von, Buchung.beginn < bis
        )
        .order_by(Buchung.beginn, Feld.reihenfolge)
    ).all()
    offene = db.scalars(select(Rechnung).where(Rechnung.status == "offen")).all()
    betraege = rechnungen.offene_betraege(db, offene)
    ueberfaellig = sum(1 for r in offene if r.faellig_am < heute)
    stornos = (
        db.scalar(
            select(func.count(Storno.id)).where(
                Storno.kostenfrei.is_(False),
                Storno.zeitpunkt >= jetzt - timedelta(days=STORNOS_TAGE),
            )
        )
        or 0
    )
    halle = db.get(HallenStatusZeile, 1)
    halle_stumm = halle is not None and jetzt - halle.empfangen_am > OHNE_KONTAKT
    aufgaben = [
        Aufgabe(ueberfaellig, "überfällige Rechnungen", "/admin/rechnungen?status=offen", True),
        Aufgabe(
            len(mitgliedschaft.offene_antraege(db)),
            "Mitgliedsanträge zu prüfen",
            "/admin/kunden/antraege",
        ),
        Aufgabe(
            len(mitgliedschaft.klaerungsfaelle(db)),
            "Buchungen zum Mitgliedspreis zu klären",
            "/admin/system/klaerung",
        ),
        Aufgabe(
            int(halle_stumm), "Halle meldet sich seit über 60 Minuten nicht", "/admin/halle", True
        ),
    ]
    return render(
        request,
        "dashboard.html",
        admin=admin,
        heute=heute,
        jetzt=jetzt,
        wochentag=WOCHENTAGE[heute.weekday()],
        buchungen=buchungen,
        rechnungen_offen=len(offene),
        summe_offen=sum((b or Decimal("0.00") for b in betraege.values()), Decimal("0.00")),
        stornos=stornos,
        stornos_tage=STORNOS_TAGE,
        aufgaben=[a for a in aufgaben if a.anzahl],
    )
