"""Zahlungsschnittstelle (A-ZAHL-5).

Welcher Anbieter neue Bezahlsitzungen erzeugt, bestimmt `ZAHLUNG_PROVIDER`. Mitgeliefert sind
`stripe` und `fake` (nur Entwicklung und Test); weitere Pakete melden ihre Klasse über die
Entry-Point-Gruppe `beachhub.zahlung` an. Nach einem Wechsel bearbeitet der frühere Anbieter seine
Rückmeldungen weiter, solange seine Zugangsdaten gesetzt sind.
"""

import logging
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from importlib import import_module
from importlib.metadata import entry_points
from typing import Protocol

from beachhub_core.config import settings

logger = logging.getLogger(__name__)


class ZahlungsFehler(Exception):  # noqa: N818 – Fachfehler heißen im Projekt ...Fehler
    pass


class ZahlungNichtMoeglich(ZahlungsFehler):
    """Diese Zahlung kommt nicht zustande; `grund` geht als Ablehnung an den Kunden."""

    def __init__(self, text: str, grund: str = "zahlung_gestoert") -> None:
        super().__init__(text)
        self.grund = grund


@dataclass(frozen=True)
class Sitzung:
    provider_ref: str
    checkout_url: str


class PaymentProvider(Protocol):
    name: str
    mindestbetrag: Decimal  # Kleinere Beträge nimmt der Anbieter nicht an.

    def erzeuge_sitzung(
        self, *, betrag: Decimal, referenz: uuid.UUID, ablauf: datetime, rueckkehr_url: str
    ) -> Sitzung: ...

    def verifiziere(self, rohdaten: str, signatur_header: str | None) -> str | None:
        """Prüft eine Rückmeldung des Anbieters und liefert die Zahlungsreferenz – oder None."""
        ...

    def status(self, provider_ref: str) -> tuple[str, Decimal]:
        """Fragt den Anbieter nach dem Stand: ("bezahlt" | "offen" | "abgebrochen", Betrag)."""
        ...

    def schliesse(self, provider_ref: str) -> None:
        """Beendet eine offene Bezahlsitzung, damit nach der Frist niemand mehr zahlt."""
        ...


_MITGELIEFERT = {
    "fake": "beachhub_core.zahlung.fake:FakeProvider",
    "stripe": "beachhub_core.zahlung.stripe:StripeProvider",
}


def _erzeuge(name: str) -> PaymentProvider:
    klasse: Callable[[], PaymentProvider]
    if name in _MITGELIEFERT:
        modul, _, attribut = _MITGELIEFERT[name].partition(":")
        klasse = getattr(import_module(modul), attribut)
    else:
        gefunden = list(entry_points(group="beachhub.zahlung", name=name))
        if not gefunden:
            raise ZahlungsFehler(f"Unbekannter Zahlungsanbieter: {name}")
        klasse = gefunden[0].load()
    return klasse()


_instanz: PaymentProvider | None = None
_fruehere: dict[str, PaymentProvider] = {}


def anbieter() -> PaymentProvider:
    global _instanz
    if _instanz is None:
        _instanz = _erzeuge(settings.zahlung_provider)
    return _instanz


def anbieter_fuer(name: str) -> PaymentProvider | None:
    """Der Anbieter dieses Namens, auch nach einem Wechsel. None, wenn er nicht eingerichtet ist;
    der Fake-Anbieter zählt nur, wenn er der aktive ist."""
    try:
        if name == settings.zahlung_provider:
            return anbieter()
        if name == "fake":
            return None
        if name not in _fruehere:
            _fruehere[name] = _erzeuge(name)
        return _fruehere[name]
    except ZahlungsFehler:
        return None


def schliesse_sitzungen(paare: Iterable[tuple[str, str]]) -> None:
    """Nach dem Commit: offene Bezahlseiten (Anbieter, Referenz) beenden. Gelingt das nicht, wird
    eine spätere Zahlung Guthaben (A-ZAHL-3)."""
    for name, ref in paare:
        a = anbieter_fuer(name)
        if a is None:
            continue
        try:
            a.schliesse(ref)
        except Exception as e:
            logger.warning("Bezahlsitzung %s (%s) nicht geschlossen: %s", ref, name, e)
