"""Mitgliedsantrag, Gutscheinkauf und Codeeingabe im Portal (Stufe 2)."""

import uuid
from datetime import date, time, timedelta
from typing import Any

import pytest
from beachhub_portal.models import Anfrage
from beachhub_portal.routes import buchen as buchen_route
from beachhub_portal.services import anfragen, gutscheine
from beachhub_shared import kanal
from beachhub_shared.zeit import kombiniere
from fastapi.testclient import TestClient
from hilfen import FELD_ID, JETZT, KUNDE_ID, belegung, konto, speichere, tarif, tarife
from sqlalchemy import func, select
from sqlalchemy.orm import Session

TAG = date(2027, 11, 26)
B17, B18 = kombiniere(TAG, time(17)), kombiniere(TAG, time(18))
TERMIN = {"feld": FELD_ID, "beginn": B17.isoformat()}
CODE = "ABCD-EFGH-JKLMN"
ROH = "ABCDEFGHJKLMN"


def _angebot(**abweichend: Any) -> dict[str, Any]:
    return {
        "modell": "einheit",
        "steuer": "beim_kauf",
        "minuten": 120,
        "preis_mitglied": "20.00",
        "preis_nichtmitglied": "26.00",
        "betraege": ["25.00", "50.00"],
        "nur_mitglieder": True,
        "gueltig_tage": 730,
        **abweichend,
    }


def _gutschein(**abweichend: Any) -> dict[str, Any]:
    return {
        "code": CODE,
        "art": "kauf",
        "modell": "einheit",
        "status": "aktiv",
        "gueltig_bis": "2029-01-01",
        "minuten": 120,
        "restwert": None,
        "verbleibende_einloesungen": 1,
        "gruppenhinweis": "Gutschein – für alle einlösbar",
        **abweichend,
    }


def _stand(db: Session, version: int = 1, angebot: dict[str, Any] | None = None, **k: Any) -> None:
    speichere(db, "belegung", belegung(), version)
    speichere(db, "tarife", {**tarife(), "gutschein_angebot": angebot or _angebot()}, version)
    speichere(db, f"konto:{KUNDE_ID}", {**konto(), "gutschein_kauf": True, **k}, version)


def _post(c: TestClient, pfad: str, **daten: Any):
    return c.post(pfad, data={"csrf_token": c.csrf, **daten}, follow_redirects=False)


def _letzte(db: Session) -> Anfrage:
    a = db.scalar(select(Anfrage).order_by(Anfrage.erstellt_am.desc()))
    assert a is not None
    return a


def _anzahl(db: Session) -> int:
    return db.scalar(select(func.count(Anfrage.id))) or 0


def _antworte(db: Session, **antwort: Any) -> Anfrage:
    a = _letzte(db)
    anfragen.beantworte(db, a.id, kanal.Antwort(**antwort), JETZT)
    db.commit()
    return a


# ---- Mitgliedschaft ----


def test_antrag_wird_gestellt_und_bestaetigt(angemeldet: TestClient, db: Session) -> None:
    _stand(db)
    assert "Als Mitglied freischalten" in angemeldet.get("/konto").text
    r = _post(angemeldet, "/konto/mitgliedschaft", hinweis_text="  Nr.\n 4711 ")
    a = _letzte(db)
    assert (a.typ, a.nutzlast_json) == ("mitgliedschaft_beantragen", {"hinweis_text": "Nr. 4711"})
    assert r.headers["location"] == f"/anfrage/{a.id}"
    _antworte(db, status="ok")
    assert "Dein Antrag ist eingegangen" in angemeldet.get(f"/anfrage/{a.id}").text


def test_antrag_doppelklick_und_leere_angabe(angemeldet: TestClient, db: Session) -> None:
    _stand(db)
    _post(angemeldet, "/konto/mitgliedschaft", hinweis_text=" ")
    assert _anzahl(db) == 0
    ziele = {
        _post(angemeldet, "/konto/mitgliedschaft", hinweis_text="4711").headers["location"]
        for _ in range(2)
    }
    assert len(ziele) == 1 and _anzahl(db) == 1


def test_mitglied_stellt_keinen_antrag(angemeldet: TestClient, db: Session) -> None:
    _stand(db, mitgliedschaft="mitglied", mitglied_bis="2028-04-30")
    assert "30.04.2028" in angemeldet.get("/konto/mitgliedschaft").text
    _post(angemeldet, "/konto/mitgliedschaft", hinweis_text="4711")
    assert _anzahl(db) == 0


def test_offener_antrag_wird_angezeigt(angemeldet: TestClient, db: Session) -> None:
    _stand(db, mitgliedschaft="beantragt", antrag_am=JETZT.isoformat())
    seite = angemeldet.get("/konto/mitgliedschaft").text
    assert "vom 25.11.2027" in seite and "Angaben ersetzen" in seite


@pytest.mark.parametrize("bis,preis", [("2027-11-26", "20,00 €"), ("2027-11-25", "30,00 €")])
def test_preis_richtet_sich_nach_der_gruppe_am_termin(
    angemeldet: TestClient, db: Session, bis: str, preis: str
) -> None:
    """A-KUND-6: Heute Mitglied, am Termin (26.11.) vielleicht nicht mehr."""
    _stand(db, kundengruppe="M", mitgliedschaft="mitglied", mitglied_bis=bis)
    regeln = [tarif("M", "20.00", kundengruppe="M"), tarif("N", "30.00", kundengruppe="N")]
    speichere(
        db, "tarife", {"regeln": regeln, "gruppe_mitglied": "M", "gruppe_nichtmitglied": "N"}, 2
    )
    andere = "30,00 €" if preis == "20,00 €" else "20,00 €"
    for seite in (
        angemeldet.get("/buchen", params=TERMIN).text,
        angemeldet.get("/", params={"tag": TAG.isoformat()}).text,
    ):
        assert f">{preis}<" in seite and f">{andere}<" not in seite


def test_rechnungskunde_mit_erlaubnis_bucht_online(angemeldet: TestClient, db: Session) -> None:
    _stand(db, rechnungskunde=True, online_buchen=True)
    assert "Zahlungspflichtig buchen" in angemeldet.get("/buchen", params=TERMIN).text


# ---- Gutschein kaufen ----


@pytest.mark.parametrize("status,preis", [("nicht_mitglied", "26,00 €"), ("mitglied", "20,00 €")])
def test_kaufpreis_nach_gruppe(
    angemeldet: TestClient, db: Session, status: str, preis: str
) -> None:
    _stand(db, mitgliedschaft=status)
    seite = angemeldet.get("/gutscheine").text
    assert preis in seite and "Zahlungspflichtig kaufen" in seite
    assert ("nur DJK-Mitglieder einlösen" in seite) is (status == "mitglied")


def test_kauf_bis_zum_gutschein(angemeldet: TestClient, db: Session) -> None:
    _stand(db)
    r = _post(angemeldet, "/gutscheine/kaufen", empfaenger_email=" Bea@Example.org ")
    a = _letzte(db)
    assert a.nutzlast_json == {"empfaenger_email": "bea@example.org", "betrag": None}
    kauf = uuid.uuid4()
    _antworte(db, status="reserviert", gutschein_kauf_id=kauf, checkout_url="/test-zahlung/x")
    assert (
        angemeldet.get(r.headers["location"], follow_redirects=False).headers["location"]
        == "/test-zahlung/x"
    )
    assert "Wir prüfen deine Zahlung" in angemeldet.get(f"/anfrage/{a.id}?zurueck=1").text
    # Doppelklick, solange der Kauf offen ist: dieselbe Anfrage.
    gleich = _post(angemeldet, "/gutscheine/kaufen", empfaenger_email="bea@example.org")
    assert gleich.headers["location"] == r.headers["location"]
    _stand(
        db,
        2,
        gutscheine=[_gutschein()],
        gutschein_kaeufe_beendet=[{"id": str(kauf), "status": "abgeschlossen"}],
    )
    seite = angemeldet.get(f"/anfrage/{a.id}?zurueck=1").text
    assert "Dein Gutschein ist bezahlt" in seite and CODE in seite
    # Danach ist derselbe Kauf ein neuer Wunsch.
    neu = _post(angemeldet, "/gutscheine/kaufen", empfaenger_email="bea@example.org")
    assert neu.headers["location"] != r.headers["location"]


def test_abgebrochener_kauf_wird_erklaert(angemeldet: TestClient, db: Session) -> None:
    _stand(db)
    _post(angemeldet, "/gutscheine/kaufen")
    kauf = uuid.uuid4()
    a = _antworte(db, status="reserviert", gutschein_kauf_id=kauf, checkout_url="/test-zahlung/x")
    _stand(db, 2, gutschein_kaeufe_beendet=[{"id": str(kauf), "status": "abgebrochen"}])
    seite = angemeldet.get(f"/anfrage/{a.id}").text
    assert "nicht abgeschlossen" in seite and "Zu den Gutscheinen" in seite


@pytest.mark.parametrize("betrag", ["", "33.00", "NaN", "sNaN", "Infinity", "abc", "1e99"])
def test_wertgutschein_nur_mit_angebotenem_betrag(
    angemeldet: TestClient, db: Session, betrag: str
) -> None:
    _stand(db, angebot=_angebot(modell="wert", minuten=None))
    assert _post(angemeldet, "/gutscheine/kaufen", betrag=betrag).status_code == 303
    assert _anzahl(db) == 0
    _post(angemeldet, "/gutscheine/kaufen", betrag="50.00")
    assert _letzte(db).nutzlast_json["betrag"] == "50.00"


def test_kein_verkauf_ohne_berechtigung_oder_mit_falscher_adresse(
    angemeldet: TestClient, db: Session
) -> None:
    _stand(db)
    _post(angemeldet, "/gutscheine/kaufen", empfaenger_email="a@b.de,c@d.de")
    _stand(db, 2, gutschein_kauf=False)
    assert "kaufen" not in angemeldet.get("/gutscheine").text
    _post(angemeldet, "/gutscheine/kaufen")
    assert _anzahl(db) == 0


def test_offener_kauf_nur_mit_sicherem_link(angemeldet: TestClient, db: Session) -> None:
    offen = {
        "id": str(uuid.uuid4()),
        "status": "offen",
        "preis": "26.00",
        "reserviert_bis": (JETZT + timedelta(minutes=10)).isoformat(),
    }
    _stand(
        db,
        gutschein_kaeufe=[
            {**offen, "checkout_url": "/test-zahlung/gut"},
            {**offen, "checkout_url": "//boese.example"},
        ],
    )
    seite = angemeldet.get("/gutscheine").text
    assert "/test-zahlung/gut" in seite and "boese" not in seite


def test_gast_sieht_angebot_und_kommt_nach_anmeldung_zurueck(
    client: TestClient, db: Session, uhr_steht
) -> None:
    _stand(db)
    assert "/gutscheine#kaufen" in client.get("/").text
    r = client.get("/gutscheine", follow_redirects=False)
    assert r.headers["location"] == "/anmelden" and "bp_ziel" in r.headers["set-cookie"]


# ---- Gutschein einlösen ----


@pytest.mark.parametrize(
    "eingabe,gewaehlt,erwartet",
    [
        ("", [], []),
        (" abcd efgh jklmn ", [], [ROH]),
        (f"{CODE}, xyz;\nq", [ROH], [ROH, "XYZ", "Q"]),
        ("A" * 41, [], None),
        ("A\x00B", [], None),
        (",".join(f"C{n}" for n in range(11)), [], None),
    ],
)
def test_codes_lesen(eingabe: str, gewaehlt: list[str], erwartet: list[str] | None) -> None:
    assert gutscheine.lese_codes(eingabe, gewaehlt) == erwartet


def test_buchen_mit_auswahl_und_code(angemeldet: TestClient, db: Session) -> None:
    _stand(db, gutscheine=[_gutschein()])
    assert f'value="{CODE}"' in angemeldet.get("/buchen", params=TERMIN).text
    _post(
        angemeldet, "/buchen", **TERMIN, ende=B18.isoformat(), gutschein=[CODE], codes="zzzz-2222"
    )
    assert _letzte(db).nutzlast_json["gutschein_codes"] == [ROH, "ZZZZ2222"]


def test_abgelehnter_code_fuehrt_zurueck_zum_termin(angemeldet: TestClient, db: Session) -> None:
    _stand(db)
    _post(angemeldet, "/buchen", **TERMIN, ende=B18.isoformat(), codes="FALSCH")
    a = _antworte(db, status="abgelehnt", grund="gutschein_ungueltig")
    seite = angemeldet.get(f"/anfrage/{a.id}").text
    assert "ungültig oder schon verbraucht" in seite
    assert "Zurück zum Termin" in seite and f"/buchen?feld={FELD_ID}" in seite


def test_ip_limit_zaehlt_nur_buchungen_mit_code(
    angemeldet: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(buchen_route, "MAX_CODES_JE_IP", 2)
    _stand(db)
    daten = {**TERMIN, "ende": B18.isoformat()}
    assert [
        _post(angemeldet, "/buchen", **daten, codes=c).status_code for c in ("A", "B", "C", "")
    ] == [303, 303, 429, 303]


def test_alle_ablehnungsgruende_haben_einen_text() -> None:
    for grund in (
        "gutschein_ungueltig",
        "gutschein_abgelaufen",
        "gutschein_nicht_passend",
        "gutschein_nur_mitglieder",
        "zu_viele_gutscheine",
        "zu_viele_versuche",
        "kein_angebot",
    ):
        assert grund in anfragen.GRUENDE


def test_zurueck_von_der_bezahlseite_fuehrt_zum_zahlungslink(
    angemeldet: TestClient, db: Session
) -> None:
    _stand(db)
    _post(angemeldet, "/gutscheine/kaufen")
    for aid, ziel in ((_letzte(db).id, "/gutscheine"), (uuid.uuid4(), "/buchungen")):
        r = angemeldet.get(
            "/zahlung/zurueck", params={"anfrage": str(aid), "abbruch": "1"}, follow_redirects=False
        )
        assert r.headers["location"] == ziel
