"""Bedienbarkeit der Verwaltung: Fehlerseiten, Schutz vor Doppelklick, erhaltene Eingaben."""

import re
from datetime import date, time
from decimal import Decimal

import pyotp
import pytest
from beachhub_core import auth, clock
from beachhub_core.models import (
    AdminUser,
    Ausnahmetag,
    Betriebszeit,
    Buchung,
    Feld,
    FeldRaster,
    GuthabenBuchung,
    Kunde,
    Tarif,
)
from beachhub_core.services import buchungen, konfiguration, kunden, mitgliedschaft
from beachhub_shared.zeit import kombiniere
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

HEUTE = date(2027, 11, 25)


@pytest.fixture
def halle(db: Session) -> tuple[Feld, Kunde]:
    feld = Feld(name="Feld 1", reihenfolge=1)
    feld.raster.append(FeldRaster(wochentag=None, modus="dauer", slot_minuten=60, fenster_json=[]))
    db.add_all([feld, Tarif(name="Std", preis=Decimal("30.00"))])
    for wt in range(7):
        db.add(Betriebszeit(wochentag=wt, oeffnet=time(9), schliesst=time(23)))
    db.flush()
    kunde = kunden.lege_an(db, name="Anna", email="a@x.de")
    db.commit()
    clock.set_override(db, HEUTE)
    return feld, kunde


def _buche(db: Session, feld: Feld, kunde: Kunde, tag: date) -> Buchung:
    b = buchungen.lege_an(
        db,
        kunde_id=kunde.id,
        feld_id=feld.id,
        beginn=kombiniere(tag, time(19)),
        ende=kombiniere(tag, time(20)),
        quelle="admin",
    )
    db.commit()
    return b


def test_unbekannte_seite_zeigt_lesbare_fehlerseite(eingeloggt: TestClient) -> None:
    r = eingeloggt.get("/admin/gibt-es-nicht")
    assert r.status_code == 404
    assert "text/html" in r.headers["content-type"] and "Seite nicht gefunden" in r.text


def test_ungueltige_kennung_zeigt_lesbare_fehlerseite(eingeloggt: TestClient) -> None:
    r = eingeloggt.get("/admin/kunden/keine-uuid")
    assert r.status_code == 422 and "text/html" in r.headers["content-type"]


def test_api_fehler_bleiben_json(client: TestClient) -> None:
    r = client.get("/gibt-es-nicht")
    assert r.status_code == 404 and r.json() == {"detail": "Not Found"}


def test_erfolgreiche_anmeldungen_fuehren_nicht_zur_sperre(
    client: TestClient, admin: tuple[AdminUser, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, secret = admin
    # Jeder Code gilt nur einmal; hier geht es allein um die Zählung der Versuche.
    monkeypatch.setattr(auth, "pruefe_login", lambda *a: True)
    for _ in range(15):
        client.cookies.clear()  # angemeldet verlangt auch das Anmeldeformular ein CSRF-Token
        r = client.post(
            "/admin/login",
            data={"name": "admin", "passwort": "x", "code": pyotp.TOTP(secret).now()},
            follow_redirects=False,
        )
        assert r.status_code == 303


def test_wochenplan_mit_kaputtem_datum_zeigt_aktuelle_woche(eingeloggt: TestClient, halle) -> None:
    r = eingeloggt.get("/admin/belegung?woche=abc")
    assert r.status_code == 200 and "Do 25.11." in r.text


def test_vergangene_zeiten_sind_nicht_anklickbar(eingeloggt: TestClient, halle) -> None:
    text = eingeloggt.get("/admin/belegung?woche=2027-11-22").text
    assert "beginn=2027-11-23T19:00" not in text
    assert "beginn=2027-11-26T19:00" in text


def test_uebersicht_zeigt_heutige_buchungen(eingeloggt: TestClient, db: Session, halle) -> None:
    feld, kunde = halle
    _buche(db, feld, kunde, date(2027, 11, 26))
    clock.set_override(db, date(2027, 11, 26))
    text = eingeloggt.get("/admin").text
    assert "Freitag, 26.11.2027" in text
    assert "Anna" in text and "19:00 – 20:00" in text


def test_guthaben_doppelklick_bucht_einmal(eingeloggt: TestClient, db: Session, halle) -> None:
    _, kunde = halle
    daten = {"csrf_token": eingeloggt.csrf, "betrag": "25", "art": "manuell", "stand": "0.00"}
    url = f"/admin/kunden/{kunde.id}/guthaben"
    assert eingeloggt.post(url, data=daten, follow_redirects=False).status_code == 303
    zweite = eingeloggt.post(url, data=daten)
    assert "inzwischen geändert" in zweite.text
    assert db.query(GuthabenBuchung).count() == 1


@pytest.mark.parametrize("art,gespeichert", [("abzug", "manuell"), ("auszahlung", "auszahlung")])
def test_guthaben_verringern_mit_positivem_betrag(
    eingeloggt: TestClient, db: Session, halle, art: str, gespeichert: str
) -> None:
    _, kunde = halle
    url = f"/admin/kunden/{kunde.id}/guthaben"
    csrf = eingeloggt.csrf
    eingeloggt.post(url, data={"csrf_token": csrf, "betrag": "25", "art": "manuell"})
    r = eingeloggt.post(
        url, data={"csrf_token": csrf, "betrag": "10", "art": art}, follow_redirects=False
    )
    assert r.status_code == 303
    db.refresh(kunde)
    assert kunde.guthaben == Decimal("15.00")
    letzte = db.query(GuthabenBuchung).filter(GuthabenBuchung.betrag < 0).one()
    assert letzte.art == gespeichert


def test_verlaengern_schlaegt_kein_frueheres_ende_vor(
    eingeloggt: TestClient, db: Session, halle
) -> None:
    _, kunde = halle
    mitgliedschaft.freischalten(db, kunde, bis=date(2028, 4, 30), admin_user_id=None)
    db.commit()
    text = eingeloggt.get(f"/admin/kunden/{kunde.id}").text
    assert 'name="bis" value="2029-04-30"' in text


def test_anonymisieren_nennt_offene_punkte(eingeloggt: TestClient, db: Session, halle) -> None:
    feld, kunde = halle
    assert "Vorher klären" not in eingeloggt.get(f"/admin/kunden/{kunde.id}").text
    _buche(db, feld, kunde, date(2027, 12, 1))
    text = eingeloggt.get(f"/admin/kunden/{kunde.id}").text
    assert "Vorher klären" in text and "künftige Buchungen: 1" in text


def test_kundenformular_behaelt_eingaben(eingeloggt: TestClient, halle) -> None:
    r = eingeloggt.post(
        "/admin/kunden",
        data={"csrf_token": eingeloggt.csrf, "name": "Neue Anna", "email": "a@x.de"},
    )
    assert "bereits vergeben" in r.text and 'value="Neue Anna"' in r.text


def test_zu_lange_postleitzahl_ist_kein_serverfehler(eingeloggt: TestClient, halle) -> None:
    r = eingeloggt.post(
        "/admin/kunden",
        data={
            "csrf_token": eingeloggt.csrf,
            "name": "B",
            "email": "b@x.de",
            "adresse_plz": "1" * 50,
        },
    )
    assert r.status_code == 200 and "zu lang" in r.text


def test_geleerte_einstellung_gilt_wieder_als_vorgabe(eingeloggt: TestClient, db: Session) -> None:
    csrf = eingeloggt.csrf
    for wert in ("48", ""):
        eingeloggt.post(
            "/admin/konfiguration", data={"csrf_token": csrf, "storno_frist_stunden": wert}
        )
    db.expire_all()
    assert (
        konfiguration.hole(db, "storno_frist_stunden")
        == konfiguration.DEFAULTS["storno_frist_stunden"][1]
    )


def test_tarif_bearbeiten_fuellt_formular_und_speichert(
    eingeloggt: TestClient, db: Session, halle
) -> None:
    t = db.query(Tarif).one()
    seite = eingeloggt.get(f"/admin/tarife?bearbeiten={t.id}").text
    assert f'action="/admin/tarife/{t.id}"' in seite and 'value="30,00"' in seite
    r = eingeloggt.post(
        f"/admin/tarife/{t.id}",
        data={"csrf_token": eingeloggt.csrf, "name": "Std", "preis": "35,50", "aktiv": "1"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    db.refresh(t)
    assert t.preis == Decimal("35.50") and t.aktiv


def test_ausnahmetag_warnt_vor_bestehenden_buchungen(
    eingeloggt: TestClient, db: Session, halle
) -> None:
    feld, kunde = halle
    _buche(db, feld, kunde, date(2027, 12, 24))
    r = eingeloggt.post(
        "/admin/ausnahmetage",
        data={"csrf_token": eingeloggt.csrf, "datum": "2027-12-24", "geschlossen": "1"},
    )
    assert "besteht 1 Buchung weiter" in r.text
    assert db.query(Ausnahmetag).count() == 1


def test_lesende_rolle_sieht_hinweis(
    eingeloggt: TestClient, db: Session, admin: tuple[AdminUser, str]
) -> None:
    nutzer = db.get(AdminUser, admin[0].id)
    assert nutzer is not None
    nutzer.rolle = "lesend"
    db.commit()
    text = eingeloggt.get("/admin/kunden").text
    assert 'class="nur-lesen"' in text and "darf nur lesen" in text


def test_keine_rohen_statuswerte(eingeloggt: TestClient, db: Session, halle) -> None:
    feld, kunde = halle
    b = _buche(db, feld, kunde, date(2027, 12, 1))
    text = eingeloggt.get(f"/admin/belegung/buchung/{b.id}").text
    assert "bestätigt" in text and not re.search(r">\s*bestaetigt\s*<", text)


@pytest.mark.parametrize("name,erwartet", [("Feld 3", "Feld 3"), ("3", "Feld 3")])
def test_feldbezeichnung_ohne_doppelung(name: str, erwartet: str) -> None:
    assert Feld(name=name).bezeichnung == erwartet
