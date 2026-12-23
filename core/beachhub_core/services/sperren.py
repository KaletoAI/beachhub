import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from beachhub_core.models import Buchung, Feld, Sperre, Storno
from beachhub_core.services import audit, gutschein_sperren

# Spaltenlänge von `sperre.grund`.
MAX_GRUND = 200


class SperrenFehler(Exception):  # noqa: N818
    pass


def _nicht_verdrahtet(db: Session, buchung: Buchung, **kw: Any) -> None:
    raise RuntimeError(
        "sperren.STORNIERE ist nicht gesetzt (storno-Service registriert sich in Task 11)"
    )


STORNIERE: Callable[..., Any] = _nicht_verdrahtet


def betroffene_buchungen(
    db: Session, *, feld_ids: list[uuid.UUID] | None, beginn: datetime, ende: datetime
) -> list[Buchung]:
    q = select(Buchung).where(
        Buchung.status.in_(Buchung.AKTIVE_STATUS), Buchung.beginn < ende, Buchung.ende > beginn
    )
    if feld_ids is not None:
        q = q.where(Buchung.feld_id.in_(feld_ids))
    return list(db.scalars(q.order_by(Buchung.beginn)).all())


def _ueberlappt(
    db: Session, *, feld_ids: list[uuid.UUID] | None, beginn: datetime, ende: datetime
) -> bool:
    q = select(Sperre.id).where(Sperre.beginn < ende, Sperre.ende > beginn)
    if feld_ids is not None:
        q = q.where(or_(Sperre.feld_id.in_(feld_ids), Sperre.feld_id.is_(None)))
    return db.scalars(q.limit(1)).first() is not None


def lege_an(
    db: Session,
    *,
    feld_ids: list[uuid.UUID] | None,
    beginn: datetime,
    ende: datetime,
    grund: str,
    admin_user_id: uuid.UUID | None,
    entscheidungen: dict[uuid.UUID, str],
    stornos: list[Storno] | None = None,
) -> list[Sperre]:
    """Legt die Sperre an und storniert die zu stornierenden betroffenen Buchungen kostenfrei.
    `stornos` sammelt die dabei erzeugten Stornos für Mail und Belege nach dem Commit."""
    if feld_ids is not None and not feld_ids:
        raise SperrenFehler("feld_fehlt")
    if ende <= beginn:
        raise SperrenFehler("zeitraum_ungueltig")
    if len(grund) > MAX_GRUND:
        raise SperrenFehler("grund_zu_lang")
    if _ueberlappt(db, feld_ids=feld_ids, beginn=beginn, ende=ende):
        raise SperrenFehler("ueberlappt")
    betroffen = betroffene_buchungen(db, feld_ids=feld_ids, beginn=beginn, ende=ende)
    for b in betroffen:
        if entscheidungen.get(b.id) not in ("behalten", "stornieren"):
            raise SperrenFehler("entscheidung_fehlt")
    sperrkontext = gutschein_sperren.bereite_buchungen_vor(
        db, (b.id for b in betroffen if entscheidungen[b.id] == "stornieren")
    )
    # Reihenfolge Kunde → Feld wie beim Buchen. Unter der Feldsperre erneut prüfen: Was seit der
    # ersten Prüfung gebucht oder gesperrt wurde, braucht einen neuen Durchlauf – sonst stünden
    # Buchung und Sperre nebeneinander, ohne dass der Betreiber entschieden hätte.
    felder = select(Feld.id).order_by(Feld.id).with_for_update()
    db.scalars(felder if feld_ids is None else felder.where(Feld.id.in_(feld_ids))).all()
    if _ueberlappt(db, feld_ids=feld_ids, beginn=beginn, ende=ende):
        raise SperrenFehler("ueberlappt")
    jetzt_betroffen = betroffene_buchungen(db, feld_ids=feld_ids, beginn=beginn, ende=ende)
    if {b.id for b in jetzt_betroffen} != {b.id for b in betroffen}:
        raise gutschein_sperren.GutscheinVorbereitungWiederholen(
            "Die Belegung hat sich gerade geändert. Bitte erneut ausführen."
        )
    ergebnis: list[Sperre] = []
    fids: list[uuid.UUID | None] = list(feld_ids) if feld_ids is not None else [None]
    for fid in fids:
        s = Sperre(feld_id=fid, beginn=beginn, ende=ende, grund=grund)
        db.add(s)
        db.flush()
        audit.protokolliere(
            db,
            quelle="admin",
            objekt_typ="sperre",
            objekt_id=s.id,
            vorher=None,
            nachher=audit.als_dict(s),
            admin_user_id=admin_user_id,
        )
        ergebnis.append(s)
    for b in betroffen:
        if entscheidungen[b.id] == "stornieren":
            st = STORNIERE(
                db,
                b,
                durch="betreiber",
                kostenfrei=True,
                grund=f"Sperre: {grund}",
                sperrkontext=sperrkontext,
                admin_user_id=admin_user_id,
            )
            if stornos is not None:
                stornos.append(st)
    from beachhub_core.services import lesestand

    lesestand.markiere_geaendert(db, "belegung")
    return ergebnis


def loesche(db: Session, sperre: Sperre, admin_user_id: uuid.UUID | None) -> None:
    audit.protokolliere(
        db,
        quelle="admin",
        objekt_typ="sperre",
        objekt_id=sperre.id,
        vorher=audit.als_dict(sperre),
        nachher=None,
        admin_user_id=admin_user_id,
    )
    db.delete(sperre)
    db.flush()
    from beachhub_core.services import lesestand

    lesestand.markiere_geaendert(db, "belegung")
