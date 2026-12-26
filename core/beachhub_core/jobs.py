import logging

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import select
from sqlalchemy.orm import Session

from beachhub_core import clock, zahlung
from beachhub_core.database import SessionLocal
from beachhub_core.models import Gutschein, Kunde, Zahlung
from beachhub_core.services import (
    benachrichtigung,
    guthaben,
    gutschein_kauf,
    gutschein_sperren,
    gutscheine,
    halle,
    lesestand,
    mitgliedschaft,
    online_buchung,
)

logger = logging.getLogger(__name__)
_scheduler: BackgroundScheduler | None = None


def verfall_ausfuehren(db: Session) -> int:
    """Reservierungen mit abgelaufener Zahlungsfrist verfallen lassen (A-ZAHL-3)."""
    verfallen = gutschein_sperren.fuehre_transaktion_aus(
        db, lambda: online_buchung.verfalle_abgelaufene(db)
    )
    if verfallen:
        zahlung.schliesse_sitzungen(
            db.execute(
                select(Zahlung.provider, Zahlung.provider_ref).where(
                    Zahlung.buchung_id.in_([b.id for b in verfallen]),
                    Zahlung.status == Zahlung.OFFEN,
                )
            )
            .tuples()
            .all()
        )
    for b in verfallen:
        benachrichtigung.zahlungsfrist_abgelaufen(db, b)
    return len(verfallen)


def gutschein_verfall_ausfuehren(db: Session) -> int:
    return gutschein_sperren.fuehre_transaktion_aus(db, lambda: gutscheine.verfalle(db))


def gutschein_kaufabbruch_ausfuehren(db: Session) -> int:
    """Eigene Transaktion: keine neuen Kaufkunden nach Buchungs-/Belegsperren entdecken."""
    offen = db.scalars(
        select(Zahlung.id)
        .join(Gutschein, Gutschein.zahlung_id == Zahlung.id)
        .where(Gutschein.status == Gutschein.OFFEN)
    ).all()
    anzahl = gutschein_sperren.fuehre_transaktion_aus(
        db, lambda: gutschein_kauf.brich_abgelaufene_ab(db)
    )
    if anzahl:
        zahlung.schliesse_sitzungen(
            db.execute(
                select(Zahlung.provider, Zahlung.provider_ref).where(
                    Zahlung.id.in_(offen), Zahlung.status == Zahlung.ABGEBROCHEN
                )
            )
            .tuples()
            .all()
        )
    return anzahl


def _job_gutschein_kaufabbruch() -> None:
    with SessionLocal() as db:
        try:
            gutschein_kaufabbruch_ausfuehren(db)
        except Exception:
            logger.exception("Abbruch abgelaufener Gutscheinkäufe fehlgeschlagen")


def _job_gutschein_verfall() -> None:
    with SessionLocal() as db:
        try:
            gutschein_verfall_ausfuehren(db)
        except Exception:
            logger.exception("Verfall der Gutscheine fehlgeschlagen")


def _job_lesestand() -> None:
    with SessionLocal() as db:
        try:
            lesestand.verarbeite_geaenderte(db)
        except Exception:
            logger.exception("Lesestand-Aktualisierung fehlgeschlagen")


def mitgliedschaft_ausfuehren(db: Session) -> None:
    """Jahresabgleich melden und an den Ablauf der Mitgliedschaft erinnern (A-KUND-5, A-MAIL-2).
    Erst committen, dann Mails – ein Rollback darf keine Mail zurücklassen."""
    lauf = mitgliedschaft.tageslauf(db)
    db.commit()
    if lauf.abgleich is not None:
        benachrichtigung.abgleich_faellig(lauf.abgleich)
    for kunde_id in lauf.erinnert:
        k = db.get(Kunde, kunde_id)
        if k is not None:
            benachrichtigung.mitgliedschaft_erinnerung(db, k)


def saisonende_ausfuehren(db: Session) -> None:
    """Guthabenliste zum Saisonende melden (A-ZAHL-4) – erst committen, dann mailen."""
    lauf = guthaben.saisonende_faellig(db)
    db.commit()
    if lauf is not None:
        benachrichtigung.guthabenliste(*lauf)


def _job_saisonende() -> None:
    with SessionLocal() as db:
        try:
            saisonende_ausfuehren(db)
        except Exception:
            logger.exception("Guthabenliste zum Saisonende fehlgeschlagen")


def _job_mitgliedschaft() -> None:
    with SessionLocal() as db:
        try:
            mitgliedschaft_ausfuehren(db)
        except Exception:
            logger.exception("Tageslauf der Mitgliedschaft fehlgeschlagen")


def _job_verfall() -> None:
    with SessionLocal() as db:
        try:
            verfall_ausfuehren(db)
        except Exception:
            logger.exception("Verfall der Reservierungen fehlgeschlagen")


def hallenplan_nachts(db: Session) -> None:
    """Die Fenster von Hallenplan und Belegung wandern jede Nacht einen Tag weiter. Ohne neue
    Version fehlte der Halle nach und nach der letzte Tag, und das Portal zeigte Abos und Sperren
    am Fensterende als frei, auch wenn sich keine Buchung ändert."""
    lesestand.markiere_geaendert(db, "belegung", "hallenplan")
    db.commit()
    lesestand.verarbeite_geaenderte(db)


def _job_hallenplan() -> None:
    with SessionLocal() as db:
        try:
            hallenplan_nachts(db)
        except Exception:
            logger.exception("Nächtlicher Hallenplan fehlgeschlagen")


def _job_halle_kontakt() -> None:
    with SessionLocal() as db:
        try:
            halle.pruefe_kontakt(db, clock.now(db))
        except Exception:
            logger.exception("Prüfung des Hallenkontakts fehlgeschlagen")


def starte_scheduler() -> BackgroundScheduler:
    global _scheduler
    s = BackgroundScheduler(timezone="Europe/Berlin")
    s.add_job(_job_lesestand, IntervalTrigger(minutes=5), id="lesestand", replace_existing=True)
    s.add_job(_job_verfall, IntervalTrigger(minutes=1), id="verfall", replace_existing=True)
    s.add_job(
        _job_gutschein_kaufabbruch,
        IntervalTrigger(minutes=1),
        id="gutschein_kaufabbruch",
        replace_existing=True,
    )
    s.add_job(
        _job_mitgliedschaft,
        CronTrigger(hour=7, minute=0),
        id="mitgliedschaft",
        replace_existing=True,
    )
    s.add_job(
        _job_saisonende,
        CronTrigger(hour=7, minute=5, timezone="Europe/Berlin"),
        id="saisonende",
        replace_existing=True,
    )
    s.add_job(
        _job_halle_kontakt, IntervalTrigger(minutes=5), id="halle_kontakt", replace_existing=True
    )
    s.add_job(
        _job_hallenplan,
        CronTrigger(hour=0, minute=5),
        id="hallenplan_nachts",
        replace_existing=True,
    )
    s.add_job(
        _job_gutschein_verfall,
        CronTrigger(hour=0, minute=20, timezone="Europe/Berlin"),
        id="gutschein_verfall",
        replace_existing=True,
    )
    s.start()
    _scheduler = s
    return s


def stoppe_scheduler() -> None:
    global _scheduler
    if _scheduler:
        _scheduler.shutdown(wait=False)
        _scheduler = None
