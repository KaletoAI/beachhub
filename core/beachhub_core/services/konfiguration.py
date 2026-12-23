"""Konfigurationswerte: Defaults im Code, Überschreibung in der Tabelle `konfiguration`."""

import re
import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from beachhub_core.models import Konfiguration, Kunde
from beachhub_core.services import audit

# Rechnungs- und Gutscheinbeträge werden als DECIMAL(10, 2) gespeichert.
_MAX_GELDBETRAG = Decimal("99999999.99")


class TagMonat(str):
    """Ein jährlicher Stichtag ohne Jahr, gespeichert als "TT.MM." (etwa "30.04.")."""

    __slots__ = ()

    def __new__(cls, roh: str) -> "TagMonat":
        m = re.fullmatch(r"\s*(\d{1,2})\.(\d{1,2})\.?\s*", roh)
        if m is None:
            raise ValueError("Bitte als Tag und Monat angeben, etwa 30.04.")
        tag, monat = int(m.group(1)), int(m.group(2))
        try:
            # 2027 ist kein Schaltjahr: Der 29.02. taugt nicht als jährlicher Stichtag.
            date(2027, monat, tag)
        except ValueError as e:
            raise ValueError("Diesen Tag gibt es nicht in jedem Jahr") from e
        return super().__new__(cls, f"{tag:02d}.{monat:02d}.")

    @property
    def tag(self) -> int:
        return int(self[:2])

    @property
    def monat(self) -> int:
        return int(self[3:5])

    def im_jahr(self, jahr: int) -> date:
        return date(jahr, self.monat, self.tag)


class Obergrenze(str):
    """Höchstzahl je Buchung: volle Einheiten oder eine positive ganze Zahl."""

    __slots__ = ()

    def __new__(cls, roh: str) -> "Obergrenze":
        wert = roh.strip().lower().replace(" ", "_")
        if wert == "volle_einheiten":
            return super().__new__(cls, wert)
        if not re.fullmatch(r"\d+", wert) or int(wert) < 1:
            raise ValueError("Bitte volle_einheiten oder eine ganze Zahl ab 1 angeben")
        return super().__new__(cls, str(int(wert)))

    @property
    def zahl(self) -> int | None:
        return None if self == "volle_einheiten" else int(self)


class Betragsliste(str):
    """Positive Centbeträge, sortiert und ohne doppelte Einträge."""

    __slots__ = ()

    def __new__(cls, roh: str) -> "Betragsliste":
        betraege: set[Decimal] = set()
        for teil in roh.split(";"):
            try:
                betrag = Decimal(teil.strip().replace(",", "."))
                if not betrag.is_finite() or betrag <= 0:
                    raise ValueError("Bitte positive, endliche Eurobeträge angeben")
                if betrag > _MAX_GELDBETRAG:
                    raise ValueError("Eurobeträge dürfen höchstens 99.999.999,99 Euro betragen")
                cent = betrag.quantize(Decimal("0.01"))
                if betrag != cent:
                    raise ValueError("Eurobeträge dürfen höchstens zwei Nachkommastellen haben")
            except InvalidOperation as e:
                raise ValueError("Bitte Eurobeträge mit Semikolon getrennt angeben") from e
            betraege.add(cent)
        wert = "; ".join(format(b, ".2f").replace(".", ",") for b in sorted(betraege))
        return super().__new__(cls, wert)

    @property
    def betraege(self) -> list[Decimal]:
        return [Decimal(teil.strip().replace(",", ".")) for teil in self.split(";")]


DEFAULTS: dict[str, tuple[type, Any]] = {
    "fenster_tage": (int, 14),
    "mindestvorlauf_minuten": (int, 60),
    "storno_frist_stunden": (int, 24),
    "abo_nur_mitglieder": (bool, True),
    "abo_freie_absagen": (int, 3),
    "zahlungsfrist_minuten": (int, 15),
    "saison_zahlungsziel_tage": (int, 14),
    "guthaben_auf_saisonrechnung": (bool, True),
    "saisonende_guthabenliste": (TagMonat, TagMonat("30.04.")),
    "rechnung_zahlungsziel_tage": (int, 14),
    "event_ust_satz": (Decimal, Decimal("19.00")),
    "mitgliedschaft_ablauf": (TagMonat, TagMonat("30.04.")),
    "mitglieder_abgleich": (TagMonat, TagMonat("31.08.")),
    "mitglied_erinnerung_tage": (int, 14),
    "heiz_vorlauf_minuten": (int, 30),
    "licht_vorlauf_minuten": (int, 5),
    "licht_nachlauf_minuten": (int, 5),
    "zutritt_vorlauf_minuten": (int, 15),
    "praesenz_alarm_minuten": (int, 10),
    "spiel_temperatur": (Decimal, Decimal("18.0")),
    "grund_temperatur": (Decimal, Decimal("0.0")),
    "antwort_hinweis_sekunden": (int, 120),
    "pin_laenge": (int, 6),
    "rechnungskunden_online_buchen": (bool, False),
    "gutschein_modell": (str, "einheit"),
    "gutschein_minuten": (int, 120),
    "gutscheine_je_buchung": (Obergrenze, Obergrenze("volle_einheiten")),
    "gutschein_preis_mitglied": (Decimal, Decimal("0.00")),
    "gutschein_preis_nichtmitglied": (Decimal, Decimal("0.00")),
    "gutschein_betraege": (Betragsliste, Betragsliste("25,00; 50,00; 100,00")),
    "mitgliedsgutschein_nur_mitglieder": (bool, True),
    "gutschein_steuer": (str, "beim_kauf"),
    "gutschein_gueltig_tage": (int, 730),
    "freicode_gueltig_tage": (int, 90),
    "rechnungskunden_gutscheinkauf": (bool, True),
    "gutschein_gastkauf": (bool, False),
}

AUSWAHL: dict[str, dict[str, str]] = {
    "gutschein_modell": {"einheit": "Buchungseinheit", "wert": "Eurobetrag mit Restwert"},
    "gutschein_steuer": {"beim_kauf": "Beim Kauf", "bei_einloesung": "Bei der Einlösung"},
}

# Diese Einstellungen verändern Angebot oder Kaufberechtigung im signierten Lesestand.
GUTSCHEIN_ANGEBOT: tuple[str, ...] = (
    "gutschein_modell",
    "gutschein_minuten",
    "gutscheine_je_buchung",
    "gutschein_preis_mitglied",
    "gutschein_preis_nichtmitglied",
    "gutschein_betraege",
    "mitgliedsgutschein_nur_mitglieder",
    "gutschein_steuer",
    "gutschein_gueltig_tage",
    "gutschein_gastkauf",
)

# Werte, die in den Plan der Halle eingehen (shared.hallenplan.PlanKonfig).
HALLEN_KONFIG: tuple[str, ...] = (
    "heiz_vorlauf_minuten",
    "spiel_temperatur",
    "grund_temperatur",
    "licht_vorlauf_minuten",
    "licht_nachlauf_minuten",
    "zutritt_vorlauf_minuten",
    "praesenz_alarm_minuten",
)

_TYP_NAME = {
    int: "int",
    Decimal: "decimal",
    str: "str",
    bool: "bool",
    TagMonat: "tagmonat",
    Obergrenze: "obergrenze",
    Betragsliste: "betraege",
}


@dataclass(frozen=True)
class Beschreibung:
    """Wie ein Konfigurationswert in der Verwaltung erscheint. Ohne diese Angaben stünden
    dort die technischen Schlüssel untereinander, die niemand ohne Spezifikation deutet."""

    gruppe: str
    name: str
    einheit: str = ""
    hilfe: str = ""


BESCHREIBUNGEN: dict[str, Beschreibung] = {
    "gutschein_modell": Beschreibung(
        "Gutscheine",
        "Gutscheinmodell",
        "",
        "Buchungseinheit: ein Feld für die eingestellte Dauer, ohne Restwert. "
        "Eurobetrag: Einlösungen verringern den Restwert.",
    ),
    "gutschein_minuten": Beschreibung(
        "Gutscheine",
        "Dauer einer Gutscheineinheit",
        "Minuten",
        "Gilt für Einheitsgutscheine und Freischaltcodes. Kürzere Buchungen verbrauchen "
        "die Einheit ganz; längere Buchungen können weitere Einheiten verwenden.",
    ),
    "gutscheine_je_buchung": Beschreibung(
        "Gutscheine",
        "Gutscheine je Buchung",
        "",
        "volle_einheiten: je voller Buchungseinheit ein Code, mindestens einer. "
        "Alternativ eine feste Obergrenze ab 1. Freischaltcodes zählen mit.",
    ),
    "gutschein_preis_mitglied": Beschreibung(
        "Gutscheine",
        "Gutscheinpreis für Mitglieder",
        "Euro",
        "Preis eines Einheitsgutscheins für Mitglieder. 0 deaktiviert den Verkauf "
        "für diese Gruppe. Der Kaufpreis wird bei der Ausgabe gespeichert.",
    ),
    "gutschein_preis_nichtmitglied": Beschreibung(
        "Gutscheine",
        "Gutscheinpreis für Nicht-Mitglieder",
        "Euro",
        "Preis eines Einheitsgutscheins für Nicht-Mitglieder. 0 deaktiviert den "
        "Verkauf für diese Gruppe. Der Kaufpreis wird bei der Ausgabe gespeichert.",
    ),
    "gutschein_betraege": Beschreibung(
        "Gutscheine",
        "Angebotene Wertgutscheinbeträge",
        "Euro",
        "Positive Beträge mit höchstens zwei Nachkommastellen, durch Semikolon getrennt. "
        "Gilt nur im Modell Eurobetrag mit Restwert.",
    ),
    "mitgliedsgutschein_nur_mitglieder": Beschreibung(
        "Gutscheine",
        "Mitgliedsgutscheine nur für Mitglieder",
        "",
        "Ja: Ein zum Mitgliedspreis gekaufter Gutschein ist nur für Mitglieder einlösbar. "
        "Gilt bei Steuer beim Kauf; bei Steuer bei der Einlösung entfällt diese Bindung.",
    ),
    "gutschein_steuer": Beschreibung(
        "Gutscheine",
        "Steuerzeitpunkt",
        "",
        "Beim Kauf: Rechnung mit dem Steuersatz der Käufergruppe. Bei der Einlösung: "
        "Kaufbeleg ohne Umsatzsteuer; Rechnung erst bei Einlösung. "
        "Die Einstellung gilt für neue Käufe.",
    ),
    "gutschein_gueltig_tage": Beschreibung(
        "Gutscheine",
        "Gültigkeit gekaufter Gutscheine",
        "Tage",
        "Ab Kaufabschluss; die Dauer wird beim Kaufwunsch gespeichert.",
    ),
    "freicode_gueltig_tage": Beschreibung(
        "Gutscheine",
        "Gültigkeit von Freischaltcodes",
        "Tage",
        "Vorgabe für neue kostenlose Codes. Bei der Ausgabe ist ein eigenes Enddatum möglich.",
    ),
    "rechnungskunden_gutscheinkauf": Beschreibung(
        "Gutscheine",
        "Rechnungskunden dürfen Gutscheine kaufen",
        "",
        "Ja: Auch Rechnungskunden kaufen Gutscheine online und bezahlen sie online.",
    ),
    "gutschein_gastkauf": Beschreibung(
        "Gutscheine",
        "Gutscheinkauf ohne Kundenkonto",
        "",
        "Vorgabe: nein. Der Gastkauf ist noch nicht verfügbar; der Kauf benötigt ein Kundenkonto.",
    ),
    "abo_freie_absagen": Beschreibung(
        "Buchung und Storno",
        "Kostenfreie Absagen im Abo",
        "je Abo",
        "So viele Termine eines Saisonabos kann der Kunde innerhalb der Stornofrist kostenfrei "
        "absagen; der bezahlte Anteil wird Guthaben, sonst sinkt die Forderung. 0 heißt: Die "
        "Saison ist fest bezahlt.",
    ),
    "fenster_tage": Beschreibung(
        "Buchung und Storno",
        "Buchungsfenster",
        "Tage",
        "So viele Tage im Voraus sehen Kunden freie Zeiten und können sie buchen.",
    ),
    "mindestvorlauf_minuten": Beschreibung(
        "Buchung und Storno",
        "Mindestvorlauf",
        "Minuten",
        "So kurz vor Beginn ist eine Buchung noch möglich.",
    ),
    "storno_frist_stunden": Beschreibung(
        "Buchung und Storno",
        "Stornofrist",
        "Stunden vor Beginn",
        "Bis zu dieser Frist ist die Stornierung kostenfrei.",
    ),
    "abo_nur_mitglieder": Beschreibung(
        "Buchung und Storno",
        "Saisonabo nur für Mitglieder",
        "",
        "Ja: Ein Abo lässt sich nur anlegen, wenn die Mitgliedschaft des Kunden bis zum letzten "
        "Termin reicht; alle Termine laufen dann zum Satz der Mitglieder. Nein: Auch "
        "Nicht-Mitglieder bekommen Abos zu ihren Konditionen.",
    ),
    "zahlungsfrist_minuten": Beschreibung(
        "Zahlung und Rechnung",
        "Zahlungsfrist",
        "Minuten",
        "So lange bleibt eine Reservierung nach der Buchung für die Online-Zahlung bestehen.",
    ),
    "saisonende_guthabenliste": Beschreibung(
        "Zahlung und Rechnung",
        "Guthabenliste zum Saisonende",
        "Tag und Monat",
        "Ab diesem Tag bekommen Sie einmal im Jahr eine E-Mail mit Anzahl und Summe der "
        "Guthaben sowie einem Link zur Guthabenliste. Wer es wünscht, bekommt es ausgezahlt.",
    ),
    "rechnung_zahlungsziel_tage": Beschreibung(
        "Zahlung und Rechnung",
        "Zahlungsziel von Einzelrechnungen",
        "Tage",
        "Für Buchungen und Events, die Sie selbst anlegen.",
    ),
    "saison_zahlungsziel_tage": Beschreibung(
        "Zahlung und Rechnung",
        "Zahlungsziel der Saisonrechnung",
        "Tage",
        "Die Saisonrechnung geht bei der Anlage eines Abos sofort an den Kunden; so lange hat er "
        "Zeit zu überweisen.",
    ),
    "guthaben_auf_saisonrechnung": Beschreibung(
        "Zahlung und Rechnung",
        "Guthaben mit der Saisonrechnung verrechnen",
        "",
        "Ja: Vorhandenes Guthaben des Kunden wird beim Erstellen der Saisonrechnung als Zahlung "
        "verrechnet; die Rechnung weist es aus. Nein: Sie verrechnen von Hand.",
    ),
    "event_ust_satz": Beschreibung(
        "Zahlung und Rechnung",
        "Steuersatz für Betreiberbuchungen",
        "Prozent",
        "Vorbelegung, wenn Sie eine Buchung oder ein Event selbst anlegen – auch wenn ein "
        "Mitglied bucht. Im Buchungsformular können Sie ihn im Einzelfall ändern.",
    ),
    "mitgliedschaft_ablauf": Beschreibung(
        "Mitgliedschaft",
        "Ablauf der Mitgliedschaft",
        "Tag und Monat",
        "Bis zu diesem Tag gilt eine Freischaltung als Mitglied (Ende der Wintermitgliedschaft). "
        "Beim Freischalten ist der nächste dieser Tage vorbelegt.",
    ),
    "mitglieder_abgleich": Beschreibung(
        "Mitgliedschaft",
        "Jährlicher Abgleich",
        "Tag und Monat",
        "An diesem Tag bekommen Sie eine E-Mail mit der Prüfliste (Kunden → Mitglieder-Abgleich). "
        "Er muss vor dem ersten Buchungsfenster der Saison liegen, sonst buchen Mitglieder die "
        "ersten Termine zu Preisen für Nicht-Mitglieder.",
    ),
    "mitglied_erinnerung_tage": Beschreibung(
        "Mitgliedschaft",
        "Erinnerung vor Ablauf",
        "Tage",
        "So viele Tage vor Ablauf der Mitgliedschaft bekommt der Kunde eine Erinnerung. "
        "0 schaltet die Erinnerung ab.",
    ),
    "heiz_vorlauf_minuten": Beschreibung(
        "Halle",
        "Heizvorlauf",
        "Minuten",
        "So lange vor der ersten Buchung eines Blocks heizt die Halle auf Spieltemperatur.",
    ),
    "spiel_temperatur": Beschreibung("Halle", "Spieltemperatur", "Grad"),
    "grund_temperatur": Beschreibung(
        "Halle",
        "Grundtemperatur",
        "Grad",
        "Temperatur außerhalb der Buchungen. 0 °C muss am Heizgerät dem Frostschutz entsprechen.",
    ),
    "licht_vorlauf_minuten": Beschreibung("Halle", "Licht an vor Beginn", "Minuten"),
    "licht_nachlauf_minuten": Beschreibung("Halle", "Licht aus nach Ende", "Minuten"),
    "zutritt_vorlauf_minuten": Beschreibung(
        "Halle",
        "Zahlencode gültig ab",
        "Minuten vor Beginn",
        "Bis zum Ende der Buchung bleibt der Code gültig.",
    ),
    "praesenz_alarm_minuten": Beschreibung(
        "Halle",
        "Alarm bei Anwesenheit ohne Buchung",
        "Minuten",
        "Meldet ein Sensor so lange Anwesenheit auf einem Feld ohne laufende Buchung, "
        "bekommen Sie eine E-Mail.",
    ),
    "antwort_hinweis_sekunden": Beschreibung(
        "Portal und Zugang",
        "Hinweis auf verzögerte Antwort",
        "Sekunden",
        "So lange wartet das Portal auf die Antwort des Hauptsystems, bevor es den Kunden "
        "um Geduld bittet.",
    ),
    "pin_laenge": Beschreibung("Portal und Zugang", "Länge des Zahlencodes", "Stellen"),
    "rechnungskunden_online_buchen": Beschreibung(
        "Portal und Zugang",
        "Rechnungskunden buchen online",
        "",
        "Nein: Rechnungskunden sehen im Portal ihre Termine, Zahlencodes und Rechnungen und "
        "sagen Abo-Termine ab, buchen aber nicht selbst. Ihre Buchungen legen Sie an.",
    ),
}

# Reihenfolge der Gruppen auf der Konfigurationsseite.
GRUPPEN: list[str] = [
    "Buchung und Storno",
    "Zahlung und Rechnung",
    "Mitgliedschaft",
    "Gutscheine",
    "Halle",
    "Portal und Zugang",
]


def gruppiert(
    werte: dict[str, Any],
) -> list[tuple[str, list[tuple[str, Any, Beschreibung, str]]]]:
    """Ordnet Werte und Darstellungsart (bool/auswahl/text) den Verwaltungsgruppen zu."""
    return [
        (
            gruppe,
            [
                (
                    schluessel,
                    werte[schluessel],
                    BESCHREIBUNGEN[schluessel],
                    "bool"
                    if DEFAULTS[schluessel][0] is bool
                    else "auswahl"
                    if schluessel in AUSWAHL
                    else "text",
                )
                for schluessel in DEFAULTS
                if schluessel in werte and BESCHREIBUNGEN[schluessel].gruppe == gruppe
            ],
        )
        for gruppe in GRUPPEN
    ]


# Kleinster und größter sinnvoller Wert. Außerhalb liefen Buchungen ins Leere: ein Zahlencode mit
# null Stellen, sofort abgelaufene Zahlungsfristen oder ein Fenster jenseits des Kalenders.
GRENZEN: dict[str, tuple[int, int]] = {
    "fenster_tage": (1, 730),
    "mindestvorlauf_minuten": (0, 60 * 24 * 30),
    "storno_frist_stunden": (0, 24 * 365),
    "abo_freie_absagen": (0, 1000),
    "zahlungsfrist_minuten": (1, 60 * 24 * 7),
    "saison_zahlungsziel_tage": (0, 365),
    "rechnung_zahlungsziel_tage": (0, 365),
    "mitglied_erinnerung_tage": (0, 365),
    "heiz_vorlauf_minuten": (0, 24 * 60),
    "licht_vorlauf_minuten": (0, 24 * 60),
    "licht_nachlauf_minuten": (0, 24 * 60),
    "zutritt_vorlauf_minuten": (0, 24 * 60),
    "praesenz_alarm_minuten": (0, 24 * 60),
    "spiel_temperatur": (0, 35),
    "grund_temperatur": (0, 35),
    "antwort_hinweis_sekunden": (1, 24 * 3600),
    "pin_laenge": (4, 10),
    "gutschein_minuten": (1, 24 * 60),
    "gutschein_gueltig_tage": (1, 36500),
    "freicode_gueltig_tage": (1, 36500),
}


def _parse(typ: type, roh: str) -> Any:
    if typ is bool:
        wert = roh.strip().lower()
        if wert in ("1", "true", "ja"):
            return True
        if wert in ("0", "false", "nein"):
            return False
        raise ValueError("Bitte ja oder nein wählen")
    if typ is Decimal:
        # Die Oberfläche zeigt Dezimalzahlen deutsch mit Komma und bekommt sie so zurück.
        try:
            zahl = Decimal(roh.strip().replace(",", "."))
        except InvalidOperation as e:
            raise ValueError("Bitte eine Zahl angeben") from e
        if not zahl.is_finite():
            raise ValueError("Bitte eine Zahl angeben")
        return zahl
    if typ is int:
        try:
            return int(roh.strip())
        except ValueError as e:
            raise ValueError("Bitte eine ganze Zahl angeben") from e
    return typ(roh)


def hole(db: Session, schluessel: str) -> Any:
    typ, default = DEFAULTS[schluessel]
    zeile = db.get(Konfiguration, schluessel)
    return _parse(typ, zeile.wert) if zeile else default


def setze(db: Session, schluessel: str, wert: Any, admin_user_id: uuid.UUID | None = None) -> None:
    typ, default = DEFAULTS[schluessel]
    zeile = db.get(Konfiguration, schluessel)
    vorher = zeile.wert if zeile else str(default)
    geparst = _parse(typ, str(wert))
    if schluessel == "abo_freie_absagen" and geparst < 0:
        raise ValueError("Kostenfreie Absagen dürfen nicht negativ sein")
    if schluessel in GRENZEN:
        unten, oben = GRENZEN[schluessel]
        if not unten <= geparst <= oben:
            raise ValueError(f"Bitte einen Wert von {unten} bis {oben} angeben")
    if schluessel == "event_ust_satz" and not Decimal("0") <= geparst < Decimal("100"):
        raise ValueError("Steuersatz ungültig")
    if schluessel in AUSWAHL and geparst not in AUSWAHL[schluessel]:
        raise ValueError("Bitte einen der vorgesehenen Werte wählen")
    if schluessel in ("gutschein_preis_mitglied", "gutschein_preis_nichtmitglied"):
        if geparst < 0:
            raise ValueError("Gutscheinpreise dürfen nicht negativ sein")
        if geparst > _MAX_GELDBETRAG:
            raise ValueError("Gutscheinpreise dürfen höchstens 99.999.999,99 Euro betragen")
        if geparst != geparst.quantize(Decimal("0.01")):
            raise ValueError("Gutscheinpreise dürfen höchstens zwei Nachkommastellen haben")
    neu = str(geparst)
    aktuell = zeile.wert if zeile else str(_parse(typ, str(default)))
    if neu == aktuell:
        # Unverändert: keine Zeile, kein Audit-Eintrag. Ein leeres Formularfeld und der
        # Vorgabewert bleiben dadurch gleichwertig.
        return
    if zeile:
        zeile.wert = neu
    else:
        db.add(Konfiguration(schluessel=schluessel, wert=neu, typ=_TYP_NAME[typ]))
        db.flush()  # damit `hole` den Wert noch vor dem Commit sieht
    audit.protokolliere(
        db,
        quelle="admin",
        objekt_typ="konfiguration",
        objekt_id=None,
        vorher={"wert": vorher},
        nachher={"wert": neu, "schluessel": schluessel},
        admin_user_id=admin_user_id,
    )
    if schluessel in (
        "fenster_tage",
        "mindestvorlauf_minuten",
        "storno_frist_stunden",
        "antwort_hinweis_sekunden",
    ):
        from beachhub_core.services import lesestand

        lesestand.markiere_geaendert(db, "belegung")
    if schluessel in HALLEN_KONFIG:
        from beachhub_core.services import lesestand

        lesestand.markiere_geaendert(db, "hallenplan")
    if schluessel == "rechnungskunden_online_buchen":
        from beachhub_core.services import lesestand

        # Der Wert steht als online_buchen im Konto-Dokument jedes Rechnungskunden.
        lesestand.markiere_rechnungskunden(db)
    if schluessel == "abo_freie_absagen":
        from beachhub_core.services import lesestand

        lesestand.markiere_rechnungskunden(db)
        lesestand.markiere_abo_kunden(db)
    if schluessel in GUTSCHEIN_ANGEBOT:
        from beachhub_core.services import lesestand

        ids = db.scalars(select(Kunde.id).where(Kunde.anonymisiert_am.is_(None))).all()
        lesestand.markiere_geaendert(db, "tarife", *(f"konto:{i}" for i in ids))
    if schluessel == "rechnungskunden_gutscheinkauf":
        from beachhub_core.services import lesestand

        lesestand.markiere_rechnungskunden(db)
        lesestand.markiere_geaendert(db, "tarife")
