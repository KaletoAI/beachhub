"""Stripe-Anbindung gegen eine nachgebildete Stripe-Schnittstelle (keine echten Aufrufe)."""

import hashlib
import hmac
import json
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from urllib.parse import parse_qs

import httpx
import pytest
from beachhub_core import clock, jobs, zahlung
from beachhub_core.config import settings
from beachhub_core.models import Buchung, Gutschein, Zahlung
from beachhub_core.services import anfragen, guthaben
from beachhub_core.zahlung.stripe import StripeProvider
from beachhub_shared import kanal
from beachhub_shared.zeit import kombiniere
from sqlalchemy import func, select
from test_gutschein_kauf import _wunsch
from test_online_buchung import D, time, welt  # noqa: F401 – Fixture

SECRET = "whsec_test"  # noqa: S105
RUECK = "https://portal.example/zahlung/zurueck?anfrage=x"


class Stripe:
    """Die drei verwendeten Endpunkte mit Zustand."""

    def __init__(self) -> None:
        self.sitzungen: dict[str, dict] = {}
        self.anfragen: list[tuple[str, str, dict, httpx.Headers]] = []
        self.stoerung: list[httpx.Response | Exception] = []

    def __call__(self, r: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(r.content.decode()).items()}
        self.anfragen.append((r.method, r.url.path, form, r.headers))
        if self.stoerung:
            s = self.stoerung.pop(0)
            if isinstance(s, Exception):
                raise s
            return s
        teile = r.url.path.removeprefix("/v1/checkout/sessions").strip("/").split("/")
        if r.method == "POST" and teile == [""]:
            ref = f"cs_test_{len(self.sitzungen)}"
            self.sitzungen[ref] = {
                "id": ref,
                "object": "checkout.session",
                "url": f"https://checkout.stripe.com/c/pay/{ref}#x",
                "status": "open",
                "payment_status": "unpaid",
                "currency": form["line_items[0][price_data][currency]"],
                "amount_total": int(form["line_items[0][price_data][unit_amount]"]),
                "metadata": {"system": form["metadata[system]"]},
            }
            return httpx.Response(200, json=self.sitzungen[ref])
        s = self.sitzungen[teile[0]]
        if teile[1:] == ["expire"]:
            if s["status"] != "open":
                return httpx.Response(400, json={"error": {"type": "invalid_request_error"}})
            s["status"] = "expired"
        return httpx.Response(200, json=s)

    def meldung(self, ref: str, typ: str = "checkout.session.completed", **neu):
        self.sitzungen[ref].update(neu)
        roh = json.dumps({"type": typ, "data": {"object": self.sitzungen[ref]}}, indent=2)
        return roh, signiere(roh)


def signiere(roh: str, secret: str = SECRET, t: str = "1798000000") -> str:
    v1 = hmac.new(secret.encode(), f"{t}.{roh}".encode(), hashlib.sha256).hexdigest()
    return f"t={t},v1={v1},v0=abc"


@pytest.fixture
def stripe(monkeypatch: pytest.MonkeyPatch) -> Stripe:
    s = Stripe()
    monkeypatch.setattr(settings, "zahlung_provider", "stripe")
    monkeypatch.setattr(settings, "zahlung_stripe_api_key", "rk_test_geheim")
    monkeypatch.setattr(settings, "zahlung_stripe_webhook_secret", SECRET)
    monkeypatch.setattr(settings, "portal_oeffentliche_url", "https://portal.example")
    monkeypatch.setattr(zahlung, "_instanz", StripeProvider(httpx.MockTransport(s)))
    monkeypatch.setattr(zahlung, "_fruehere", {})
    return s


def _sitzung(betrag: str = "30.00", ablauf: datetime | None = None) -> zahlung.Sitzung:
    return zahlung.anbieter().erzeuge_sitzung(
        betrag=Decimal(betrag),
        referenz=uuid.UUID(int=7),
        ablauf=ablauf or datetime(2020, 1, 1, tzinfo=UTC),
        rueckkehr_url=RUECK,
    )


# ---- Plugin ----


def test_sitzung_ohne_kundendaten(stripe: Stripe) -> None:
    s = _sitzung("19.99")
    assert s.checkout_url.startswith("https://checkout.stripe.com/")
    methode, pfad, form, kopf = stripe.anfragen[0]
    assert (methode, pfad) == ("POST", "/v1/checkout/sessions")
    assert form["line_items[0][price_data][unit_amount]"] == "1999"
    assert form["success_url"] == RUECK and form["cancel_url"] == RUECK + "&abbruch=1"
    assert not any("email" in k or "payment_method" in k for k in form)
    assert kopf["authorization"] == "Bearer rk_test_geheim"
    assert kopf["idempotency-key"] == f"beachhub-{uuid.UUID(int=7)}"
    rest = int(form["expires_at"]) - datetime.now(UTC).timestamp()
    assert 30 * 60 < rest <= 31 * 60


def test_lange_frist_bestimmt_den_ablauf(stripe: Stripe) -> None:
    ablauf = datetime.now(UTC) + timedelta(hours=2)
    _sitzung(ablauf=ablauf)
    assert stripe.anfragen[0][2]["expires_at"] == str(int(ablauf.timestamp()))


def test_wiederholung_mit_gleichem_schluessel(stripe: Stripe) -> None:
    stripe.stoerung = [httpx.ReadTimeout("weg")]
    assert _sitzung().provider_ref
    a, b = stripe.anfragen
    assert a[3]["idempotency-key"] == b[3]["idempotency-key"]


def test_fehler_ohne_geheimnis(stripe: Stripe) -> None:
    stripe.stoerung = [
        httpx.Response(401, json={"error": {"type": "auth", "message": "Key rk_test_geheim"}})
    ]
    with pytest.raises(zahlung.ZahlungNichtMoeglich) as e:
        _sitzung()
    assert "401" in str(e.value) and "geheim" not in str(e.value)


def test_kleinstbetrag_und_fehlende_rueckkehradresse(stripe: Stripe) -> None:
    with pytest.raises(zahlung.ZahlungNichtMoeglich) as e:
        _sitzung("0.49")
    assert e.value.grund == "betrag_zu_klein"
    with pytest.raises(zahlung.ZahlungsFehler):
        zahlung.anbieter().erzeuge_sitzung(
            betrag=Decimal("5"), referenz=uuid.uuid4(), ablauf=datetime.now(UTC), rueckkehr_url="/x"
        )
    assert stripe.anfragen == []


def test_signatur(stripe: Stripe) -> None:
    ref = _sitzung().provider_ref
    p = zahlung.anbieter()
    roh, kopf = stripe.meldung(ref, payment_status="paid", status="complete")
    assert p.verifiziere(roh, kopf) == ref
    alt = signiere(roh, "whsec_alt").removesuffix(",v0=abc")
    assert p.verifiziere(roh, alt + "," + kopf.split(",")[1]) == ref  # Secret-Wechsel
    for schlecht in (None, "", "v1=abc", "t=x,v1=ü", alt, kopf.replace("v1=", "v0=")):
        assert p.verifiziere(roh, schlecht) is None
    assert p.verifiziere(roh + " ", kopf) is None
    assert p.verifiziere(roh, kopf.replace("t=1798000000", "t=1798000001")) is None


@pytest.mark.parametrize(
    "roh",
    [
        "kein json",
        "[]",
        json.dumps({"data": {"object": {"object": "charge", "id": "ch_1"}}}),
        json.dumps({"data": {"object": {"object": "checkout.session", "id": "cs_1"}}}),
        json.dumps(
            {"data": {"object": {"object": "checkout.session", "id": "cs", "metadata": None}}}
        ),
    ],
)
def test_fremde_ereignisse_werden_ignoriert(stripe: Stripe, roh: str) -> None:
    assert zahlung.anbieter().verifiziere(roh, signiere(roh)) is None


@pytest.mark.parametrize(
    "stand,erwartet",
    [
        ({}, ("offen", "0")),
        ({"status": "complete"}, ("offen", "0")),
        ({"status": "expired"}, ("abgebrochen", "0")),
        ({"status": "complete", "payment_status": "paid"}, ("bezahlt", "30")),
        ({"payment_status": "paid", "currency": "usd"}, ("bezahlt", "0")),
        ({"payment_status": "paid", "amount_total": None}, ("bezahlt", "0")),
    ],
)
def test_status_aus_rueckfrage(stripe: Stripe, stand: dict, erwartet: tuple[str, str]) -> None:
    ref = _sitzung().provider_ref
    stripe.sitzungen[ref].update(stand)
    assert zahlung.anbieter().status(ref) == (erwartet[0], Decimal(erwartet[1]))
    assert stripe.anfragen[-1][:2] == ("GET", f"/v1/checkout/sessions/{ref}")


def test_nach_wechsel_bleibt_der_fruehere_anbieter_erreichbar(
    stripe: Stripe, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "zahlung_provider", "fake")
    monkeypatch.setattr(zahlung, "_instanz", None)
    assert zahlung.anbieter().name == "fake"
    a = zahlung.anbieter_fuer("stripe")
    assert a is not None and a.name == "stripe"
    monkeypatch.setattr(settings, "zahlung_provider", "stripe")
    assert zahlung.anbieter_fuer("fake") is None


# ---- Buchung und Gutscheinkauf ----


def _buche(db, w):
    f, k, _ = w
    if k.portal_konto_id is None:
        k.portal_konto_id = uuid.uuid4()
        db.commit()
    return anfragen.bearbeite(
        db,
        kanal.Anfrage(
            anfrage_id=uuid.uuid4(),
            typ="buchung_anfragen",
            konto_id=k.portal_konto_id,
            erstellt_am=clock.now(db),
            nutzlast={
                "feld_id": str(f.id),
                "beginn": kombiniere(D, time(19)).isoformat(),
                "ende": kombiniere(D, time(20)).isoformat(),
            },
        ),
    )


def _melde(db, roh: str, kopf: str) -> kanal.Antwort:
    antwort, _ = anfragen.bearbeite(
        db,
        kanal.Anfrage(
            anfrage_id=uuid.uuid4(),
            typ="zahlung_eingegangen",
            konto_id=None,
            erstellt_am=clock.now(db),
            nutzlast={"provider": "stripe", "rohdaten": roh, "signatur_header": kopf},
        ),
    )
    return antwort


def test_buchung_wird_durch_signierte_meldung_bestaetigt(db, welt, stripe: Stripe) -> None:  # noqa: F811
    a, _ = _buche(db, welt)
    assert a.status == "reserviert" and a.checkout_url.startswith("https://checkout.stripe.com/")
    ref = db.scalar(select(Zahlung.provider_ref))
    roh, kopf = stripe.meldung(ref, status="complete")
    assert _melde(db, roh, kopf).grund == "offen"  # verzögerter Zahlungsweg
    gefaelscht = roh.replace('"unpaid"', '"paid"')
    assert _melde(db, gefaelscht, kopf).grund == "nicht_verifiziert"
    db.expire_all()
    assert db.get(Buchung, a.buchung_id).status == "reserviert"
    spaeter = "checkout.session.async_payment_succeeded"
    roh, kopf = stripe.meldung(ref, spaeter, payment_status="paid")
    assert _melde(db, roh, kopf).status == "ok"
    db.expire_all()
    assert db.get(Buchung, a.buchung_id).status == "bestaetigt"
    assert _melde(db, roh, kopf).status == "ok"  # doppelte Zustellung
    assert len(stripe.anfragen) == 1  # keine Rückfrage nötig


def test_stoerung_rollt_alles_zurueck(db, welt, stripe: Stripe) -> None:  # noqa: F811
    _, k, _ = welt
    guthaben.buche(db, kunde=k, betrag=Decimal("10.00"), art="manuell")
    db.commit()
    stripe.stoerung = [httpx.ConnectError("weg"), httpx.ConnectError("weg")]
    antwort, nachlauf = _buche(db, welt)
    assert (antwort.status, antwort.grund) == ("abgelehnt", "zahlung_gestoert")
    assert len(nachlauf) == 1
    db.expire_all()
    assert db.scalar(select(func.count(Buchung.id))) == 0 and k.guthaben == Decimal("10.00")
    assert _buche(db, welt)[0].status == "reserviert"


def test_rest_unter_mindestbetrag_verrechnet_weniger_guthaben(db, welt, stripe) -> None:  # noqa: F811
    _, k, _ = welt
    guthaben.buche(db, kunde=k, betrag=Decimal("29.80"), art="manuell")
    db.commit()
    a, _ = _buche(db, welt)
    assert (a.zu_zahlen, a.guthaben_verrechnet) == (Decimal("0.50"), Decimal("29.50"))
    db.expire_all()
    assert k.guthaben == Decimal("0.30")


def test_verfall_schliesst_die_bezahlseite(db, welt, stripe: Stripe, mail_ausgang) -> None:  # noqa: F811
    _buche(db, welt)
    ref = db.scalar(select(Zahlung.provider_ref))
    clock.set_override(db, date(2027, 11, 26))
    db.commit()
    assert jobs.verfall_ausfuehren(db) == 1
    assert stripe.sitzungen[ref]["status"] == "expired"
    assert any(m["betreff"] == "Reservierung verfallen" for m in mail_ausgang)


def test_verfall_trotz_stripe_ausfall(db, welt, stripe: Stripe, mail_ausgang) -> None:  # noqa: F811
    a, _ = _buche(db, welt)
    clock.set_override(db, date(2027, 11, 26))
    db.commit()
    stripe.stoerung = [httpx.ConnectError("weg"), httpx.ConnectError("weg")]
    assert jobs.verfall_ausfuehren(db) == 1
    assert db.get(Buchung, a.buchung_id).status == "verfallen"
    assert any(m["betreff"] == "Reservierung verfallen" for m in mail_ausgang)


def test_gutscheinkauf_abbruch_schliesst_die_bezahlseite(db, gwelt, stripe: Stripe) -> None:
    _wunsch(db, gwelt.nichtmitglied)
    g = db.scalar(select(Gutschein))
    ref = db.get(Zahlung, g.zahlung_id).provider_ref
    assert jobs.gutschein_kaufabbruch_ausfuehren(db) == 0
    assert stripe.sitzungen[ref]["status"] == "open"
    clock.set_override(db, clock.now(db).date() + timedelta(days=1))
    db.commit()
    assert jobs.gutschein_kaufabbruch_ausfuehren(db) == 1
    assert stripe.sitzungen[ref]["status"] == "expired"
