"""Stripe Checkout (A-ZAHL-5).

Der Kunde bezahlt auf der Seite von Stripe. Welche Zahlungswege er dort sieht, legt der Betreiber
im Stripe-Dashboard fest; die Sitzung nennt deshalb keine. An Stripe gehen nur Betrag, Kennung und
Rückkehradresse, keine Kundendaten.

Rückmeldungen sind signiert. Eine Zeitgrenze gibt es bewusst nicht: Sie warten im Briefkasten des
Portals, bis das Hauptsystem sie abholt, und eine Wiederholung ändert an einer bereits
verbuchten Zahlung nichts.
"""

import hashlib
import hmac
import json
import logging
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx

from beachhub_core.config import settings
from beachhub_core.models.base import utcnow
from beachhub_core.zahlung import Sitzung, ZahlungNichtMoeglich, ZahlungsFehler

logger = logging.getLogger(__name__)

API = "https://api.stripe.com/v1/"
API_VERSION = "2026-12-16.endive"
# Kürzer lässt Stripe eine Sitzung nicht laufen (Minimum 30 Minuten, dazu Luft für die Uhren).
# Nach der Zahlungsfrist schließt das Hauptsystem sie selbst.
MINDESTLAUFZEIT = timedelta(minutes=31)
KENNUNG = "beachhub"
MAX_URL = 1000  # Spalte zahlung.checkout_url
NULL = Decimal("0.00")
OFFEN = ("offen", NULL)


def _stand(sitzung: dict[str, Any]) -> tuple[str, Decimal]:
    betrag = sitzung.get("amount_total")
    if sitzung.get("payment_status") == "paid":
        if sitzung.get("currency") != "eur" or type(betrag) is not int:
            logger.error("Stripe-Sitzung %s ohne brauchbaren Eurobetrag", sitzung.get("id"))
            return "bezahlt", NULL  # Der Kern verwirft einen Betrag von 0 als unplausibel.
        return "bezahlt", Decimal(betrag).scaleb(-2)
    if sitzung.get("status") == "expired":
        return "abgebrochen", NULL
    # Auch „complete“ ohne Geld: Bei verzögerten Zahlungswegen folgt eine weitere Meldung.
    return OFFEN


class StripeProvider:
    name = "stripe"
    mindestbetrag = Decimal("0.50")

    def __init__(self, transport: httpx.BaseTransport | None = None) -> None:
        if not settings.zahlung_stripe_api_key or not settings.zahlung_stripe_webhook_secret:
            raise ZahlungsFehler(
                "ZAHLUNG_STRIPE_API_KEY und ZAHLUNG_STRIPE_WEBHOOK_SECRET müssen gesetzt sein"
            )
        self._webhook_secret = settings.zahlung_stripe_webhook_secret.encode()
        self._client = httpx.Client(
            base_url=API,
            headers={
                "Authorization": f"Bearer {settings.zahlung_stripe_api_key}",
                "Stripe-Version": API_VERSION,
            },
            timeout=8.0,
            transport=transport,
        )
        # Zuletzt verifizierte Meldung: Ihr Inhalt ist signiert und braucht keine Rückfrage.
        self._gemeldet: tuple[str, tuple[str, Decimal]] | None = None

    def _rufe(
        self, methode: str, pfad: str, daten: dict[str, str] | None = None, schluessel: str = ""
    ) -> dict[str, Any]:
        kopf = {"Idempotency-Key": schluessel} if schluessel else {}
        for versuch in (1, 2):
            try:
                r = self._client.request(methode, pfad, data=daten, headers=kopf)
                break
            except httpx.HTTPError as e:
                # Wiederholen ist sicher: lesend, oder mit demselben Idempotency-Key.
                if versuch == 2:
                    raise ZahlungNichtMoeglich(f"Stripe nicht erreichbar: {e!r}") from e
        try:
            inhalt = r.json()
        except ValueError:
            inhalt = None
        if r.is_success and isinstance(inhalt, dict):
            return inhalt
        fehler = inhalt.get("error") if isinstance(inhalt, dict) else None
        details = fehler if isinstance(fehler, dict) else {}
        # Ohne den Meldungstext: Er kann Teile des Schlüssels enthalten.
        raise ZahlungNichtMoeglich(
            f"Stripe lehnt ab: HTTP {r.status_code}, "
            f"{details.get('type')}/{details.get('code')}/{details.get('param')}"
        )

    def erzeuge_sitzung(
        self, *, betrag: Decimal, referenz: uuid.UUID, ablauf: datetime, rueckkehr_url: str
    ) -> Sitzung:
        if not rueckkehr_url.startswith(("https://", "http://")):
            raise ZahlungsFehler("PORTAL_OEFFENTLICHE_URL fehlt: Stripe braucht eine volle Adresse")
        if betrag < self.mindestbetrag:
            raise ZahlungNichtMoeglich("Betrag unter dem Minimum", grund="betrag_zu_klein")
        ende = max(ablauf, utcnow() + MINDESTLAUFZEIT)
        s = self._rufe(
            "POST",
            "checkout/sessions",
            {
                "mode": "payment",
                "locale": "de",
                "line_items[0][quantity]": "1",
                "line_items[0][price_data][currency]": "eur",
                "line_items[0][price_data][unit_amount]": str(int(betrag.scaleb(2))),
                "line_items[0][price_data][product_data][name]": settings.betreiber_name,
                "client_reference_id": str(referenz),
                "metadata[system]": KENNUNG,
                "expires_at": str(int(ende.timestamp())),
                "success_url": rueckkehr_url,
                "cancel_url": rueckkehr_url + ("&" if "?" in rueckkehr_url else "?") + "abbruch=1",
            },
            schluessel=f"{KENNUNG}-{referenz}",
        )
        ref, url = s.get("id"), s.get("url")
        if not isinstance(ref, str) or not isinstance(url, str) or len(url) > MAX_URL:
            raise ZahlungNichtMoeglich("Stripe liefert keine brauchbare Bezahlseite")
        return Sitzung(provider_ref=ref, checkout_url=url)

    def _signatur_gueltig(self, rohdaten: str, kopf: str) -> bool:
        teile = [t.strip().partition("=") for t in kopf.split(",")]
        zeit = next((wert for name, _, wert in teile if name == "t"), "")
        if not (zeit.isascii() and zeit.isdigit()):
            return False
        erwartet = hmac.new(
            self._webhook_secret, f"{zeit}.{rohdaten}".encode(), hashlib.sha256
        ).hexdigest()
        # Beim Wechsel des Secrets sendet Stripe mehrere Signaturen; eine passende genügt.
        return any(
            hmac.compare_digest(erwartet.encode(), wert.encode())
            for name, _, wert in teile
            if name == "v1"
        )

    def verifiziere(self, rohdaten: str, signatur_header: str | None) -> str | None:
        if not signatur_header or not self._signatur_gueltig(rohdaten, signatur_header):
            return None
        try:
            ereignis = json.loads(rohdaten)
            sitzung = ereignis["data"]["object"]
            if sitzung["object"] != "checkout.session":
                return None
            # Dasselbe Stripe-Konto kann auch andere Verkäufe abwickeln.
            if sitzung["metadata"]["system"] != KENNUNG:
                return None
            ref = sitzung["id"]
        except (ValueError, KeyError, TypeError):
            return None
        if not isinstance(ref, str) or not ref:
            return None
        self._gemeldet = (ref, _stand(sitzung))
        return ref

    def status(self, provider_ref: str) -> tuple[str, Decimal]:
        if self._gemeldet is not None and self._gemeldet[0] == provider_ref:
            return self._gemeldet[1]
        return _stand(self._rufe("GET", f"checkout/sessions/{provider_ref}"))

    def schliesse(self, provider_ref: str) -> None:
        self._rufe(
            "POST", f"checkout/sessions/{provider_ref}/expire", schluessel=f"zu-{provider_ref}"
        )
