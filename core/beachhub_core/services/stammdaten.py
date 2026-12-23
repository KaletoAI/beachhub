import uuid
from datetime import date, time
from decimal import Decimal
from typing import Any, TypeVar

from sqlalchemy import select
from sqlalchemy.orm import Session

from beachhub_core.models import Ausnahmetag, Betriebszeit, Feld, FeldRaster, Tarif
from beachhub_core.services import audit

T = TypeVar("T")


class StammdatenFehler(Exception):  # noqa: N818
    pass


# Betroffenes Lesestand-Dokument je Objekttyp (Gruppennamen speisen das Tarif-Dokument über
# kundengruppen.aendere, nicht über diese Tabelle).
_LESESTAND_DOKUMENT = {
    "feld": "belegung",
    "feld_raster": "belegung",
    "betriebszeit": "belegung",
    "ausnahmetag": "belegung",
    "tarif": "tarife",
}


def _markiere_lesestand(db: Session, typ: str) -> None:
    dokument = _LESESTAND_DOKUMENT.get(typ)
    if dokument:
        from beachhub_core.services import lesestand

        lesestand.markiere_geaendert(db, dokument)


def _pruefe_zeiten(oeffnet: time, schliesst: time) -> None:
    if schliesst != time(0, 0) and schliesst <= oeffnet:
        raise StammdatenFehler("Schließzeit muss nach der Öffnungszeit liegen")


def _log(
    db: Session,
    typ: str,
    obj: Any,
    vorher: dict[str, Any] | None,
    admin_user_id: uuid.UUID | None,
    geloescht: bool = False,
) -> None:
    audit.protokolliere(
        db,
        quelle="admin",
        objekt_typ=typ,
        objekt_id=obj.id,
        vorher=vorher,
        nachher=None if geloescht else audit.als_dict(obj),
        admin_user_id=admin_user_id,
    )


def _anlegen(db: Session, typ: str, obj: T, admin_user_id: uuid.UUID | None) -> T:
    db.add(obj)
    db.flush()
    _log(db, typ, obj, None, admin_user_id)
    _markiere_lesestand(db, typ)
    return obj


def _aendern(db: Session, typ: str, obj: T, admin_user_id: uuid.UUID | None, **felder: Any) -> T:
    vorher = audit.als_dict(obj)
    for k, v in felder.items():
        setattr(obj, k, v)
    db.flush()
    _log(db, typ, obj, vorher, admin_user_id)
    _markiere_lesestand(db, typ)
    return obj


def _loeschen(db: Session, typ: str, obj: Any, admin_user_id: uuid.UUID | None) -> None:
    _log(db, typ, obj, audit.als_dict(obj), admin_user_id, geloescht=True)
    db.delete(obj)
    db.flush()
    _markiere_lesestand(db, typ)


def feld_anlegen(
    db: Session, *, admin_user_id: uuid.UUID | None, name: str, reihenfolge: int
) -> Feld:
    if not name.strip():
        raise StammdatenFehler("Name fehlt")
    return _anlegen(db, "feld", Feld(name=name.strip(), reihenfolge=reihenfolge), admin_user_id)


def feld_aendern(
    db: Session, feld: Feld, *, admin_user_id: uuid.UUID | None, **felder: Any
) -> Feld:
    if "name" in felder and not str(felder["name"] or "").strip():
        raise StammdatenFehler("Name fehlt")
    return _aendern(db, "feld", feld, admin_user_id, **felder)


def _pruefe_fenster(fenster: list[tuple[str, str]]) -> None:
    """Ein unlesbares oder überlappendes Fenster ließe Wochenplan und Buchungen abstürzen."""
    minuten = []
    for von, bis in fenster:
        try:
            a, b = time.fromisoformat(von), time.fromisoformat(bis)
        except ValueError as e:
            raise StammdatenFehler("Zeitfenster bitte als HH:MM-HH:MM angeben") from e
        if len(von) != 5 or len(bis) != 5:
            raise StammdatenFehler("Zeitfenster bitte als HH:MM-HH:MM angeben")
        beginn = a.hour * 60 + a.minute
        ende = b.hour * 60 + b.minute or 24 * 60
        if ende <= beginn:
            raise StammdatenFehler("Ein Zeitfenster muss nach seinem Beginn enden")
        minuten.append((beginn, ende))
    minuten.sort()
    if any(vor[1] > nach[0] for vor, nach in zip(minuten, minuten[1:], strict=False)):
        raise StammdatenFehler("Zeitfenster dürfen sich nicht überschneiden")


def raster_setzen(
    db: Session,
    feld: Feld,
    *,
    admin_user_id: uuid.UUID | None,
    wochentag: int | None,
    modus: str,
    slot_minuten: int | None,
    fenster: list[tuple[str, str]],
) -> FeldRaster:
    if wochentag is not None and not 0 <= wochentag <= 6:
        raise StammdatenFehler("Wochentag ungültig")
    if modus not in ("dauer", "fenster"):
        raise StammdatenFehler("Art des Rasters ungültig")
    if modus == "dauer" and (not slot_minuten or slot_minuten <= 0):
        raise StammdatenFehler("Slot-Dauer in Minuten fehlt")
    if modus == "fenster" and not fenster:
        raise StammdatenFehler("Mindestens ein Zeitfenster angeben")
    if modus == "fenster":
        _pruefe_fenster(fenster)
    for r in list(feld.raster):
        if r.wochentag == wochentag:
            _loeschen(db, "feld_raster", r, admin_user_id)
    neu = FeldRaster(
        feld_id=feld.id,
        wochentag=wochentag,
        modus=modus,
        slot_minuten=slot_minuten if modus == "dauer" else None,
        fenster_json=[[a, b] for a, b in fenster] if modus == "fenster" else [],
    )
    return _anlegen(db, "feld_raster", neu, admin_user_id)


def raster_loeschen(db: Session, raster: FeldRaster, *, admin_user_id: uuid.UUID | None) -> None:
    _loeschen(db, "feld_raster", raster, admin_user_id)


def betriebszeit_anlegen(
    db: Session,
    *,
    admin_user_id: uuid.UUID | None,
    wochentag: int,
    oeffnet: time,
    schliesst: time,
    gueltig_von: date | None,
    gueltig_bis: date | None,
) -> Betriebszeit:
    _pruefe_zeiten(oeffnet, schliesst)
    if gueltig_von and gueltig_bis and gueltig_bis < gueltig_von:
        raise StammdatenFehler("„Gültig bis“ liegt vor „Gültig von“")
    # Eine Saisonzeit darf die Grundzeit überlagern (`slots_db.BETRIEBSZEIT_VORRANG`). Zwei Zeiten
    # mit demselben Gültigkeitszeitraum wären dagegen nicht zu unterscheiden.
    if db.scalar(
        select(Betriebszeit.id).where(
            Betriebszeit.wochentag == wochentag,
            Betriebszeit.gueltig_von.is_not_distinct_from(gueltig_von),
            Betriebszeit.gueltig_bis.is_not_distinct_from(gueltig_bis),
        )
    ):
        raise StammdatenFehler(
            "Für diesen Wochentag und Zeitraum gibt es schon eine Betriebszeit – "
            "bitte zuerst die alte löschen"
        )
    return _anlegen(
        db,
        "betriebszeit",
        Betriebszeit(
            wochentag=wochentag,
            oeffnet=oeffnet,
            schliesst=schliesst,
            gueltig_von=gueltig_von,
            gueltig_bis=gueltig_bis,
        ),
        admin_user_id,
    )


def betriebszeit_loeschen(
    db: Session, bz: Betriebszeit, *, admin_user_id: uuid.UUID | None
) -> None:
    _loeschen(db, "betriebszeit", bz, admin_user_id)


def ausnahmetag_anlegen(
    db: Session,
    *,
    admin_user_id: uuid.UUID | None,
    datum: date,
    geschlossen: bool,
    oeffnet: time | None,
    schliesst: time | None,
    grund: str,
) -> Ausnahmetag:
    if not geschlossen:
        if oeffnet is None or schliesst is None:
            raise StammdatenFehler("Sonderöffnung braucht Öffnungs- und Schließzeit")
        _pruefe_zeiten(oeffnet, schliesst)
    return _anlegen(
        db,
        "ausnahmetag",
        Ausnahmetag(
            datum=datum, geschlossen=geschlossen, oeffnet=oeffnet, schliesst=schliesst, grund=grund
        ),
        admin_user_id,
    )


def ausnahmetag_loeschen(db: Session, a: Ausnahmetag, *, admin_user_id: uuid.UUID | None) -> None:
    _loeschen(db, "ausnahmetag", a, admin_user_id)


def _pruefe_tarif(preis: Decimal, uhrzeit_von: time | None, uhrzeit_bis: time | None) -> None:
    if preis < 0:
        raise StammdatenFehler("Preis darf nicht negativ sein")
    if (uhrzeit_von is None) != (uhrzeit_bis is None):
        raise StammdatenFehler("Uhrzeit von und bis gemeinsam angeben")


def tarif_anlegen(
    db: Session, *, admin_user_id: uuid.UUID | None, name: str, preis: Decimal, **kriterien: Any
) -> Tarif:
    _pruefe_tarif(preis, kriterien.get("uhrzeit_von"), kriterien.get("uhrzeit_bis"))
    return _anlegen(db, "tarif", Tarif(name=name.strip(), preis=preis, **kriterien), admin_user_id)


def tarif_aendern(
    db: Session, t: Tarif, *, admin_user_id: uuid.UUID | None, **felder: Any
) -> Tarif:
    preis = felder.get("preis", t.preis)
    uhrzeit_von = felder.get("uhrzeit_von", t.uhrzeit_von)
    uhrzeit_bis = felder.get("uhrzeit_bis", t.uhrzeit_bis)
    _pruefe_tarif(preis, uhrzeit_von, uhrzeit_bis)
    return _aendern(db, "tarif", t, admin_user_id, **felder)


def tarif_deaktivieren(db: Session, t: Tarif, *, admin_user_id: uuid.UUID | None) -> Tarif:
    return _aendern(db, "tarif", t, admin_user_id, aktiv=False)
