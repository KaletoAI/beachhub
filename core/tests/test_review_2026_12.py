"""Regressionstests zum Gesamtreview vom 23.12.2026 (Fachdienste)."""

import threading
from datetime import date, time
from decimal import Decimal

import pytest
from beachhub_core import clock, jobs
from beachhub_core.database import SessionLocal
from beachhub_core.models import (
    Betriebszeit,
    Buchung,
    Feld,
    FeldRaster,
    GuthabenBuchung,
    LesestandVersion,
    Rechnung,
    Sperre,
    Tarif,
)
from beachhub_core.routes._form import t_betrag, t_fenster
from beachhub_core.services import (
    belegung,
    buchungen,
    guthaben,
    gutschein_sperren,
    konfiguration,
    kunden,
    lesestand,
    online_buchung,
    rechnungen,
    slots_db,
    sperren,
    stammdaten,
    storno,
)
from beachhub_shared.zeit import kombiniere
from sqlalchemy import select
from sqlalchemy.orm import Session

D = date(2027, 12, 1)


@pytest.fixture
def welt(db: Session):
    f = Feld(name="F1", reihenfolge=1)
    f.raster.append(FeldRaster(wochentag=None, modus="dauer", slot_minuten=60, fenster_json=[]))
    db.add_all([f, Tarif(name="Std", preis=Decimal("30.00"))])
    for wt in range(7):
        db.add(Betriebszeit(wochentag=wt, oeffnet=time(9), schliesst=time(23)))
    db.flush()
    k = kunden.lege_an(db, name="A", email="a@x.de")
    db.commit()
    clock.set_override(db, date(2027, 11, 25))
    return f, k


def _reserviere(db: Session, f: Feld, k, tag: date = D) -> Buchung:
    import uuid

    guthaben.buche(db, kunde=k, betrag=Decimal("10.00"), art="manuell")
    erg = online_buchung.anfragen(
        db,
        kunde=k,
        anfrage_id=uuid.uuid4(),
        feld_id=f.id,
        beginn=kombiniere(tag, time(19)),
        ende=kombiniere(tag, time(20)),
        rueckkehr_url="/zahlung/zurueck?anfrage=x",
    )
    db.commit()
    b = db.get(Buchung, erg.antwort.buchung_id)
    assert b is not None and b.status == Buchung.RESERVIERT and k.guthaben == Decimal("0.00")
    return b


# ---- Guthaben einer unbezahlten Reservierung ----
@pytest.mark.parametrize("kostenfrei", [None, True, False])
def test_betreiberstorno_einer_reservierung_gibt_guthaben_zurueck(
    db: Session, welt, kostenfrei: bool | None
) -> None:
    f, k = welt
    b = _reserviere(db, f, k)
    # Innerhalb der Stornofrist: „automatisch“ wäre für eine bestätigte Buchung kostenpflichtig.
    konfiguration.setze(db, "storno_frist_stunden", 24 * 14)
    s = storno.storniere(db, b, durch="betreiber", kostenfrei=kostenfrei)
    db.commit()
    assert s.kostenfrei is True
    assert k.guthaben == Decimal("10.00")
    arten = db.scalars(select(GuthabenBuchung.art).order_by(GuthabenBuchung.created_at)).all()
    assert list(arten) == ["manuell", "verrechnung", "rueckbuchung"]


def test_sperre_gibt_guthaben_einer_reservierung_zurueck(db: Session, welt) -> None:
    f, k = welt
    b = _reserviere(db, f, k)
    sperren.lege_an(
        db,
        feld_ids=[f.id],
        beginn=b.beginn,
        ende=b.ende,
        grund="Turnier",
        admin_user_id=None,
        entscheidungen={b.id: "stornieren"},
    )
    db.commit()
    assert b.status == Buchung.STORNIERT and k.guthaben == Decimal("10.00")


def test_onlinerechnung_weist_verrechnetes_guthaben_aus(db: Session, welt, mail_ausgang) -> None:
    import json

    from beachhub_core.models import Zahlung
    from beachhub_core.services import rechnung_pdf
    from beachhub_shared import kanal

    f, k = welt
    _reserviere(db, f, k)
    ref = db.scalar(select(Zahlung.provider_ref))
    erg = online_buchung.zahlung_eingegangen(
        db,
        kanal.ZahlungEingegangen(
            provider="fake",
            rohdaten=json.dumps({"ref": ref, "ergebnis": "bezahlt", "betrag": "20.00"}),
        ),
    )
    db.commit()
    for schritt in erg.nach_commit:
        schritt(db)
    r = db.scalar(select(Rechnung))
    assert r is not None
    assert rechnungen.zahlungsaufteilung(db, r) == (Decimal("20.00"), Decimal("10.00"))
    seite = rechnung_pdf.html(r)
    assert "20,00" in seite and "10,00" in seite
    mail = next(m for m in mail_ausgang if m["betreff"].startswith("Rechnung "))
    assert "10,00 € haben wir mit Ihrem Guthaben verrechnet" in mail["text"]


# ---- Sperren ----
def test_sperre_ohne_feld_wird_abgelehnt(db: Session, welt) -> None:
    with pytest.raises(sperren.SperrenFehler, match="feld_fehlt"):
        sperren.lege_an(
            db,
            feld_ids=[],
            beginn=kombiniere(D, time(18)),
            ende=kombiniere(D, time(20)),
            grund="",
            admin_user_id=None,
            entscheidungen={},
        )


def test_sperre_bemerkt_gleichzeitige_buchung(
    db: Session, welt, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Eine Buchung, die nach der ersten Prüfung festgeschrieben wird, braucht eine Entscheidung."""
    f, k = welt
    fid, kid = f.id, k.id
    original = gutschein_sperren.bereite_buchungen_vor
    gebucht = False

    def dazwischen(sitzung: Session, *a, **kw):
        nonlocal gebucht
        if not gebucht:
            gebucht = True
            with SessionLocal() as andere:
                buchungen.lege_an(
                    andere,
                    feld_id=fid,
                    kunde_id=kid,
                    beginn=kombiniere(D, time(19)),
                    ende=kombiniere(D, time(20)),
                )
                andere.commit()
        return original(sitzung, *a, **kw)

    monkeypatch.setattr(sperren.gutschein_sperren, "bereite_buchungen_vor", dazwischen)

    def vorgang() -> None:
        sperren.lege_an(
            db,
            feld_ids=None,
            beginn=kombiniere(D, time(18)),
            ende=kombiniere(D, time(22)),
            grund="",
            admin_user_id=None,
            entscheidungen={},
        )

    with pytest.raises(sperren.SperrenFehler, match="entscheidung_fehlt"):
        gutschein_sperren.fuehre_transaktion_aus(db, vorgang)
    db.rollback()
    assert db.scalar(select(Sperre)) is None


# ---- Raster und Betriebszeiten ----
@pytest.mark.parametrize("roh", ["19-21", "19.00-21.00", "19:00-25:00", "21:00-19:00", "x-y"])
def test_zeitfenster_ungueltig(roh: str) -> None:
    with pytest.raises(ValueError):
        t_fenster(roh)


def test_zeitfenster_normalisiert() -> None:
    assert t_fenster("9:00-11:00, 22:00-00:00") == [("09:00", "11:00"), ("22:00", "00:00")]


def test_raster_prueft_fenster_im_dienst(db: Session, welt) -> None:
    f, _ = welt
    for fenster in ([("19", "21")], [("19:00", "21:00"), ("20:00", "22:00")]):
        with pytest.raises(stammdaten.StammdatenFehler):
            stammdaten.raster_setzen(
                db,
                f,
                admin_user_id=None,
                wochentag=None,
                modus="fenster",
                slot_minuten=None,
                fenster=fenster,
            )


def test_befristete_betriebszeit_gewinnt(db: Session, welt) -> None:
    f, _ = welt
    stammdaten.betriebszeit_anlegen(
        db,
        admin_user_id=None,
        wochentag=D.weekday(),
        oeffnet=time(12),
        schliesst=time(14),
        gueltig_von=date(2027, 11, 1),
        gueltig_bis=date(2027, 12, 31),
    )
    db.commit()
    assert [s.beginn for s in slots_db.tages_slots(db, f, D)] == [
        kombiniere(D, time(12)),
        kombiniere(D, time(13)),
    ]
    erste = next(
        z for z in lesestand.baue_belegung(db).betriebszeiten if z.wochentag == D.weekday()
    )
    assert erste.gueltig_von is not None


def test_doppelte_betriebszeit_wird_abgelehnt(db: Session, welt) -> None:
    with pytest.raises(stammdaten.StammdatenFehler):
        stammdaten.betriebszeit_anlegen(
            db,
            admin_user_id=None,
            wochentag=0,
            oeffnet=time(8),
            schliesst=time(12),
            gueltig_von=None,
            gueltig_bis=None,
        )


def test_wochenplan_zeigt_buchung_ohne_slot(db: Session, welt) -> None:
    f, k = welt
    b = buchungen.lege_an(
        db,
        feld_id=f.id,
        kunde_id=k.id,
        beginn=kombiniere(D, time(19)),
        ende=kombiniere(D, time(21)),
    )
    stammdaten.ausnahmetag_anlegen(
        db,
        admin_user_id=None,
        datum=D,
        geschlossen=True,
        oeffnet=None,
        schliesst=None,
        grund="Feiertag",
    )
    db.commit()
    tag = next(t for t in belegung.wochenplan(db, f, date(2027, 11, 29)) if t.datum == D)
    assert [(z.art, z.buchung.id, z.ausserhalb) for z in tag.zellen] == [("buchung", b.id, True)]


# ---- Eingaben ----
@pytest.mark.parametrize(
    ("roh", "wert"),
    [("1.000", "1000.00"), ("1.250,50", "1250.50"), ("12.5", "12.50"), ("-1.000", "-1000.00")],
)
def test_betrag_mit_tausenderpunkt(roh: str, wert: str) -> None:
    assert t_betrag(roh) == Decimal(wert)


@pytest.mark.parametrize("roh", ["12,345", "abc", "NaN", "1.00.0"])
def test_betrag_ungueltig(roh: str) -> None:
    with pytest.raises(ValueError):
        t_betrag(roh)


@pytest.mark.parametrize(
    ("schluessel", "wert"),
    [
        ("pin_laenge", "0"),
        ("pin_laenge", "3"),
        ("fenster_tage", "10000000000"),
        ("zahlungsfrist_minuten", "0"),
        ("storno_frist_stunden", "-1"),
    ],
)
def test_einstellungen_haben_grenzen(db: Session, schluessel: str, wert: str) -> None:
    with pytest.raises(ValueError):
        konfiguration.setze(db, schluessel, wert)


# ---- Lesestand ----
def test_markierung_geht_bei_gleichzeitiger_veroeffentlichung_nicht_verloren(
    db: Session, welt
) -> None:
    """B findet die Markierung bereits gesetzt vor; der Verteiler setzt sie zurück, bevor B
    festschreibt. Nach dem Commit von B muss sie wieder stehen."""
    lesestand_schluessel()
    lesestand.markiere_geaendert(db, "belegung")
    db.commit()
    with SessionLocal() as b:
        lesestand.markiere_geaendert(b, "belegung")
        with SessionLocal() as verteiler:
            lesestand.publiziere(verteiler, "belegung")
            verteiler.commit()
        b.commit()
    db.expire_all()
    assert db.get(LesestandVersion, "belegung").geaendert is True


def test_markierung_nach_rollback_ohne_wirkung(db: Session, welt) -> None:
    lesestand.markiere_geaendert(db, "konto:x")
    db.rollback()
    db.commit()
    assert db.get(LesestandVersion, "konto:x") is None


def test_kaputter_schluessel_loescht_keine_markierung(
    db: Session, welt, monkeypatch: pytest.MonkeyPatch
) -> None:
    lesestand_schluessel()
    lesestand.markiere_geaendert(db, "belegung")
    db.commit()

    def kaputt() -> str:
        raise ValueError("Schlüssel unlesbar")

    monkeypatch.setattr(lesestand, "_privat", kaputt)
    assert lesestand.verarbeite_geaenderte(db) == []
    zeile = db.get(LesestandVersion, "belegung")
    assert zeile is not None and zeile.geaendert is True


def test_nachtlauf_erneuert_auch_die_belegung(db: Session, welt) -> None:
    lesestand_schluessel()
    lesestand.verarbeite_geaenderte(db)
    vorher = db.get(LesestandVersion, "belegung")
    alt = vorher.version if vorher else 0
    jobs.hallenplan_nachts(db)
    db.expire_all()
    assert db.get(LesestandVersion, "belegung").version > alt


def lesestand_schluessel() -> None:
    from beachhub_core.config import settings

    if not settings.signatur_privatschluessel_pfad.exists():
        lesestand.erzeuge_schluessel()


def test_sperre_wartet_auf_laufende_buchung(db: Session, welt) -> None:
    """Die Sperre nimmt die Feldsperre: Sie wartet auf eine noch offene Buchungstransaktion."""
    f, k = welt
    fid, kid = f.id, k.id
    ergebnis: list[BaseException | None] = []

    def sperre() -> None:
        with SessionLocal() as s:
            try:
                gutschein_sperren.fuehre_transaktion_aus(
                    s,
                    lambda: sperren.lege_an(
                        s,
                        feld_ids=[fid],
                        beginn=kombiniere(D, time(18)),
                        ende=kombiniere(D, time(22)),
                        grund="",
                        admin_user_id=None,
                        entscheidungen={},
                    ),
                )
                ergebnis.append(None)
            except sperren.SperrenFehler as e:
                ergebnis.append(e)

    with SessionLocal() as a:
        buchungen.lege_an(
            a,
            feld_id=fid,
            kunde_id=kid,
            beginn=kombiniere(D, time(19)),
            ende=kombiniere(D, time(20)),
        )
        t = threading.Thread(target=sperre)
        t.start()
        t.join(0.5)
        assert t.is_alive()
        a.commit()
    t.join(10)
    assert str(ergebnis[0]) == "entscheidung_fehlt"
