"""Befunde des Gesamtreviews vom Dezember 2026: Doppelklick, offene Adressen, Bedienbarkeit."""

import re
import uuid
from datetime import date, time, timedelta
from types import SimpleNamespace

import pytest
from beachhub_portal import auth
from beachhub_portal.config import settings
from beachhub_portal.models import Anfrage, Konto
from beachhub_portal.services import anfragen, briefkasten
from beachhub_shared import kanal
from beachhub_shared.zeit import kombiniere
from fastapi.testclient import TestClient
from hilfen import FELD_ID, JETZT, KUNDE_ID, belegung, buchung, konto, speichere, tarife
from sqlalchemy import func, select
from sqlalchemy.orm import Session

TAG = date(2027, 11, 26)
B17, B18 = kombiniere(TAG, time(17)), kombiniere(TAG, time(18))
TERMIN = {"feld": FELD_ID, "beginn": B17.isoformat()}


@pytest.fixture
def welt(db: Session) -> None:
    speichere(db, "belegung", belegung())
    speichere(db, "tarife", tarife())
    speichere(db, f"konto:{KUNDE_ID}", konto(guthaben="12.50"))


def _buche(c: TestClient) -> str:
    daten = {**TERMIN, "ende": B18.isoformat(), "csrf_token": c.csrf}
    return c.post("/buchen", data=daten, follow_redirects=False).headers["location"]


def _antworte(db: Session, **antwort) -> Anfrage:
    a = db.scalar(select(Anfrage).order_by(Anfrage.erstellt_am.desc()))
    anfragen.beantworte(db, a.id, kanal.Antwort(**antwort), JETZT)
    db.commit()
    return a


def _vor_csrf(c: TestClient) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', c.get("/anmelden").text).group(1)


# ---- Doppelklick-Schutz ----


@pytest.mark.parametrize("status", ["storniert", "verfallen"])
def test_neue_buchung_direkt_nach_storno(
    angemeldet: TestClient, welt, db: Session, status: str
) -> None:
    erste = _buche(angemeldet)
    bid = uuid.uuid4()
    _antworte(db, status="bestaetigt", buchung_id=bid)
    speichere(
        db, f"konto:{KUNDE_ID}", konto(buchungen=[buchung(B17, B18, status=status, id=str(bid))])
    )
    assert _buche(angemeldet) != erste


def test_doppelklick_nach_bestaetigung_bleibt_eine_anfrage(
    angemeldet: TestClient, welt, db: Session
) -> None:
    erste = _buche(angemeldet)
    bid = uuid.uuid4()
    _antworte(db, status="bestaetigt", buchung_id=bid)
    assert _buche(angemeldet) == erste  # Lesestand kennt die Buchung noch nicht
    speichere(db, f"konto:{KUNDE_ID}", konto(buchungen=[buchung(B17, B18, id=str(bid))]))
    assert _buche(angemeldet) == erste


@pytest.mark.parametrize(
    "antwort", [{"status": "fehler"}, {"status": "abgelehnt", "grund": "konto_unbekannt"}]
)
def test_nach_fehler_sofort_neuer_versuch(
    angemeldet: TestClient, welt, db: Session, antwort: dict[str, str]
) -> None:
    erste = _buche(angemeldet)
    _antworte(db, **antwort)
    assert _buche(angemeldet) != erste


# ---- Offene Adresse für Zahlungsrückmeldungen ----


def test_rueckmeldung_nur_fuer_erlaubte_anbieter(client: TestClient, db: Session) -> None:
    assert client.post("/zahlung/rueckmeldung/irgendwer", content=b"{}").status_code == 404
    assert db.scalar(select(func.count(Anfrage.id))) == 0


def test_rueckmeldung_bei_vollem_briefkasten_503(
    client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(briefkasten, "MAX_OFFEN", 1)
    assert client.post("/zahlung/rueckmeldung/stripe", content=b"{}").status_code == 200
    assert client.post("/zahlung/rueckmeldung/stripe", content=b"{}").status_code == 503


def test_rueckmeldung_mit_nul_zeichen_kein_500(client: TestClient) -> None:
    assert client.post("/zahlung/rueckmeldung/stripe", content=b"a\x00b").status_code == 200


def test_kundenanfragen_gehen_rueckmeldungen_vor(
    angemeldet: TestClient, welt, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(anfragen, "HOECHSTENS", 2)
    for _ in range(3):
        briefkasten.nimm_an(db, provider="stripe", rohdaten="{}", signatur_header=None)
    _buche(angemeldet)
    typen = [a.typ for a in anfragen.abholen(db, JETZT)]
    assert len(typen) == 2 and "buchung_anfragen" in typen


# ---- Zählung der Versuche ----


@pytest.mark.parametrize(
    "a,b,gleich",
    [
        ("2001:db8:1:2::1", "2001:db8:1:2:ffff::9", True),
        ("2001:db8:1:2::1", "2001:db8:1:3::1", False),
        ("::ffff:192.0.2.1", "192.0.2.1", True),
        ("192.0.2.1", "192.0.2.2", False),
    ],
)
def test_ip_schluessel(a: str, b: str, gleich: bool) -> None:
    def ip(host: str) -> str:
        return auth.client_ip(SimpleNamespace(client=SimpleNamespace(host=host)))  # type: ignore[arg-type]

    assert (ip(a) == ip(b)) is gleich


def test_gesamtgrenze_fuer_anmeldemails(
    client: TestClient, mail_ausgang, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(auth, "MAX_MAILS_GESAMT", 2)
    token = _vor_csrf(client)
    codes = [
        client.post("/anmelden", data={"email": f"{n}@x.de", "csrf_token": token}).status_code
        for n in "abc"
    ]
    assert codes == [200, 200, 429] and len(mail_ausgang) == 2


# ---- Eingaben und Fehlerseiten ----


def test_nul_zeichen_im_namen_wird_bereinigt(angemeldet: TestClient, welt, db: Session) -> None:
    r = angemeldet.post(
        "/konto/name",
        data={"anzeigename": "An\x00na\n Berg", "csrf_token": angemeldet.csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303
    db.expire_all()
    assert db.get(Konto, angemeldet.konto_id).anzeigename == "An na Berg"


def test_ungueltige_eingaben_zeigen_lesbare_seite(angemeldet: TestClient, welt) -> None:
    r = angemeldet.get("/anfrage/keine-uuid")
    assert r.status_code == 422 and "text/html" in r.headers["content-type"]
    assert "Meine Buchungen" in r.text or ">Buchungen</a>" in r.text


def test_serverfehler_zeigt_lesbare_seite(monkeypatch: pytest.MonkeyPatch) -> None:
    from beachhub_portal.main import app
    from beachhub_portal.services import lesestand

    def kaputt(_db: Session) -> None:
        raise RuntimeError("geheime Einzelheit")

    monkeypatch.setattr(lesestand, "belegung", kaputt)
    r = TestClient(app, raise_server_exceptions=False).get("/")
    assert r.status_code == 500 and "schiefgegangen" in r.text and "geheime" not in r.text


def test_formular_erneuert_csrf_cookie(client: TestClient) -> None:
    erstes = _vor_csrf(client)
    antwort = client.get("/anmelden")
    assert auth.VOR_CSRF_COOKIE in antwort.headers.get("set-cookie", "")
    assert erstes in antwort.text  # dasselbe Token, nur mit neuer Laufzeit


# ---- Bedienung ----


def _melde_an(c: TestClient, mail_ausgang: list) -> str:
    token = _vor_csrf(c)
    c.post("/anmelden", data={"email": "anna@example.org", "csrf_token": token})
    code = re.search(r"\b(\d{6})\b", mail_ausgang[-1]["text"]).group(1)
    return c.post(
        "/anmelden/code",
        data={"email": "anna@example.org", "code": code, "csrf_token": token},
        follow_redirects=False,
    ).headers["location"]


def test_nach_anmeldung_zurueck_zum_termin(
    client: TestClient, welt, db: Session, uhr_steht, mail_ausgang
) -> None:
    db.add(Konto(email="anna@example.org", anzeigename="Anna"))
    db.commit()
    client.get("/buchen", params=TERMIN)
    ziel = _melde_an(client, mail_ausgang)
    assert ziel.startswith("/buchen?") and FELD_ID in ziel
    assert client.get(ziel).status_code == 200


def test_neues_konto_kommt_nach_dem_namen_zum_termin(
    client: TestClient, welt, uhr_steht, mail_ausgang
) -> None:
    client.get("/buchen", params=TERMIN)
    assert _melde_an(client, mail_ausgang) == "/willkommen"
    seite = client.get("/willkommen").text
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', seite).group(1)
    r = client.post(
        "/willkommen", data={"anzeigename": "Anna", "csrf_token": csrf}, follow_redirects=False
    )
    assert r.headers["location"].startswith("/buchen?")


@pytest.mark.parametrize(
    "ziel", ["//evil.example", "https://evil.example", "/abmelden", "/buchen?x=\\evil", "/konto/x"]
)
def test_fremde_ziele_werden_nicht_angenommen(ziel: str) -> None:
    anfrage = SimpleNamespace(cookies={auth.ZIEL_COOKIE: auth._ziel_signer.dumps(ziel)})
    assert auth.gemerktes_ziel(anfrage) == "/"  # type: ignore[arg-type]


def test_nach_zahlung_wird_geprueft_statt_erneut_aufgefordert(
    angemeldet: TestClient, welt, db: Session
) -> None:
    _buche(angemeldet)
    a = _antworte(
        db, status="reserviert", buchung_id=uuid.uuid4(), checkout_url="/test-zahlung/fake_x"
    )
    seite = angemeldet.get(f"/zahlung/zurueck?anfrage={a.id}").text
    assert "Wir prüfen deine Zahlung" in seite and "Zur Zahlung" in seite


def test_guthaben_beim_buchen_und_im_konto(angemeldet: TestClient, welt) -> None:
    assert "12,50 €" in angemeldet.get("/buchen", params=TERMIN).text
    assert "12,50 €" in angemeldet.get("/konto").text
    assert "12,50 €" in angemeldet.get("/konto/loeschen").text


def test_rechnungskunde_sieht_hinweis_statt_formular(
    angemeldet: TestClient, welt, db: Session
) -> None:
    speichere(db, f"konto:{KUNDE_ID}", {**konto(), "rechnungskunde": True, "online_buchen": False})
    seite = angemeldet.get("/buchen", params=TERMIN).text
    assert "Als Rechnungskunde" in seite and "<form" not in seite


def test_restkontingent_bleibt_nach_der_absage_sichtbar(angemeldet: TestClient, welt) -> None:
    pfad = "/buchungen?meldung=abo_storniert_kostenfrei"
    assert "Verbleibende freie Absagen: 2." in angemeldet.get(f"{pfad}&rest=2").text
    assert "Verbleibende" not in angemeldet.get(f"{pfad}&rest=<b>x").text


def test_slots_nennen_grund_statt_strich(angemeldet: TestClient, welt, db: Session) -> None:
    speichere(db, "belegung", belegung(mindestvorlauf_minuten=120))
    seite = angemeldet.get("/").text
    assert "vorbei" in seite and "zu kurzfristig" in seite
    assert "17:00–18:00" in seite


def test_fusszeile_nennt_pflichtangaben(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "impressum_url", "https://halle.example/impressum")
    assert 'href="https://halle.example/impressum"' in client.get("/anmelden").text


def test_zaehlung_raeumt_auf(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth, "MAX_SCHLUESSEL", 3)
    uhr = SimpleNamespace(monotonic=lambda: 0.0)
    monkeypatch.setattr(auth, "_time", uhr)
    for n in range(5):
        auth.pruefe_rate_limit(f"x:{n}", 5)
    uhr.monotonic = lambda: timedelta(hours=1).total_seconds()
    auth.pruefe_rate_limit("neu", 5)
    assert set(auth._versuche) == {"neu"}
