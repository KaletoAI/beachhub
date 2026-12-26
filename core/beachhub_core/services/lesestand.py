import logging
import os
import time
import uuid
from datetime import date, datetime, timedelta
from typing import Any

from beachhub_shared import hallenplan, signatur
from beachhub_shared import lesestand as schema
from sqlalchemy import event, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from beachhub_core import clock
from beachhub_core.config import settings
from beachhub_core.models import (
    Ausnahmetag,
    Betriebszeit,
    Buchung,
    Dauerbuchung,
    Feld,
    Gutschein,
    GutscheinEinloesung,
    Kunde,
    Kundengruppe,
    LesestandVersion,
    Rechnung,
    Sperre,
    Storno,
    Tarif,
    Zahlung,
    utcnow,
)
from beachhub_core.services import (
    gutschein_codes,
    konfiguration,
    kunden,
    kundengruppen,
    mitgliedschaft,
    pin,
    slots_db,
)

logger = logging.getLogger(__name__)

# In `Session.info`: Dokumente, die diese Transaktion markiert hat (siehe `_markiere_beim_commit`).
_MARKIERT = "lesestand_markiert"


class DokumentUnbekannt(Exception):  # noqa: N818
    """Name ohne Gegenstück: unbekanntes Dokument, ungültige UUID oder gelöschter Kunde."""


def erzeuge_schluessel() -> str:
    pfad = settings.signatur_privatschluessel_pfad
    priv, pub = signatur.erzeuge_schluesselpaar()
    pfad.parent.mkdir(parents=True, exist_ok=True)
    # O_EXCL sorgt für ein atomares "nur anlegen, wenn noch nicht vorhanden" inklusive
    # FileExistsError, ohne die Lücke zwischen exists()-Prüfung und write.
    fd = os.open(pfad, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(priv + "\n")
    return pub


def _privat() -> str:
    return signatur.lade_privatschluessel(settings.signatur_privatschluessel_pfad)


def oeffentlicher_schluessel() -> str:
    return signatur.oeffentlicher_schluessel(_privat())


def baue_belegung(db: Session) -> schema.BelegungInhalt:
    heute = clock.today(db)
    fenster = konfiguration.hole(db, "fenster_tage")
    von, bis = clock.now(db) - timedelta(days=1), clock.now(db) + timedelta(days=fenster + 1)
    felder = db.scalars(select(Feld).where(Feld.aktiv.is_(True)).order_by(Feld.reihenfolge)).all()
    belegt: dict[str, list[schema.Zeitraum]] = {}
    for f in felder:
        zr = [
            schema.Zeitraum(beginn=b.beginn, ende=b.ende)
            for b in db.scalars(
                select(Buchung).where(
                    Buchung.feld_id == f.id,
                    Buchung.status.in_(Buchung.AKTIVE_STATUS),
                    Buchung.beginn < bis,
                    Buchung.ende > von,
                )
            )
        ]
        zr += [
            schema.Zeitraum(beginn=s.beginn, ende=s.ende)
            for s in db.scalars(
                select(Sperre).where(
                    or_(Sperre.feld_id == f.id, Sperre.feld_id.is_(None)),
                    Sperre.beginn < bis,
                    Sperre.ende > von,
                )
            )
        ]
        belegt[str(f.id)] = sorted(zr, key=lambda z: z.beginn)
    return schema.BelegungInhalt(
        felder=[
            schema.FeldInfo(
                id=str(f.id),
                name=f.name,
                reihenfolge=f.reihenfolge,
                raster=[
                    schema.RasterInfo(
                        wochentag=r.wochentag,
                        modus=r.modus,
                        slot_minuten=r.slot_minuten,
                        fenster=r.fenster_json,
                    )
                    for r in f.raster
                ],
            )
            for f in felder
        ],
        betriebszeiten=[
            schema.BetriebszeitInfo(
                wochentag=b.wochentag,
                oeffnet=b.oeffnet,
                schliesst=b.schliesst,
                gueltig_von=b.gueltig_von,
                gueltig_bis=b.gueltig_bis,
            )
            for b in db.scalars(select(Betriebszeit).order_by(*slots_db.BETRIEBSZEIT_VORRANG))
        ],
        ausnahmetage=[
            schema.AusnahmeInfo(
                datum=a.datum, geschlossen=a.geschlossen, oeffnet=a.oeffnet, schliesst=a.schliesst
            )
            for a in db.scalars(select(Ausnahmetag).where(Ausnahmetag.datum >= heute))
        ],
        fenster_tage=fenster,
        mindestvorlauf_minuten=konfiguration.hole(db, "mindestvorlauf_minuten"),
        belegt=belegt,
        storno_frist_stunden=konfiguration.hole(db, "storno_frist_stunden"),
        antwort_hinweis_sekunden=konfiguration.hole(db, "antwort_hinweis_sekunden"),
    )


def baue_tarife(db: Session) -> schema.TarifeInhalt:
    heute = clock.today(db)
    regeln = db.scalars(
        select(Tarif)
        .where(Tarif.aktiv.is_(True), or_(Tarif.gueltig_bis.is_(None), Tarif.gueltig_bis >= heute))
        .order_by(Tarif.created_at)
    ).all()
    return schema.TarifeInhalt(
        regeln=[
            schema.TarifInfo(
                name=t.name,
                preis=t.preis,
                feld_id=str(t.feld_id) if t.feld_id else None,
                wochentag=t.wochentag,
                uhrzeit_von=t.uhrzeit_von,
                uhrzeit_bis=t.uhrzeit_bis,
                kundengruppe=(
                    db.get(Kundengruppe, t.kundengruppe_id).name  # type: ignore[union-attr]
                    if t.kundengruppe_id
                    else None
                ),
                gueltig_von=t.gueltig_von,
                gueltig_bis=t.gueltig_bis,
            )
            for t in regeln
        ],
        gutschein_angebot=schema.GutscheinAngebot(
            modell=konfiguration.hole(db, "gutschein_modell"),
            steuer=konfiguration.hole(db, "gutschein_steuer"),
            minuten=(
                konfiguration.hole(db, "gutschein_minuten")
                if konfiguration.hole(db, "gutschein_modell") == "einheit"
                else None
            ),
            preis_mitglied=konfiguration.hole(db, "gutschein_preis_mitglied"),
            preis_nichtmitglied=konfiguration.hole(db, "gutschein_preis_nichtmitglied"),
            betraege=konfiguration.hole(db, "gutschein_betraege").betraege,
            nur_mitglieder=(
                konfiguration.hole(db, "gutschein_steuer") == "beim_kauf"
                and konfiguration.hole(db, "mitgliedsgutschein_nur_mitglieder")
            ),
            gueltig_tage=konfiguration.hole(db, "gutschein_gueltig_tage"),
        ),
        gruppe_mitglied=kundengruppen.mitglied(db).name,
        gruppe_nichtmitglied=kundengruppen.nicht_mitglied(db).name,
    )


def baue_konto(db: Session, kunde: Kunde) -> schema.KontoInhalt:
    from beachhub_core.services import storno as storno_dienst

    jetzt = clock.now(db)
    buchungen = db.scalars(
        select(Buchung)
        .where(Buchung.kunde_id == kunde.id, Buchung.beginn >= jetzt - timedelta(days=90))
        .order_by(Buchung.beginn)
    ).all()
    rest_je_abo: dict[uuid.UUID, int] = {}
    out = []
    for b in buchungen:
        s = db.scalar(select(Storno).where(Storno.buchung_id == b.id))
        # Nur bestätigte Buchungen haben eine gültige PIN; eine Reservierung ist noch nicht bezahlt.
        zeige_pin = b.status == Buchung.BESTAETIGT and b.ende > jetzt and b.pin_verschluesselt
        # Offene Reservierung: Link zur Bezahlseite, solange nicht bezahlt (Hauptspec § 8.1).
        offene_zahlung = (
            db.scalar(
                select(Zahlung)
                .where(Zahlung.buchung_id == b.id, Zahlung.status != Zahlung.BEZAHLT)
                .order_by(Zahlung.created_at.desc())
                .limit(1)
            )
            if b.status == Buchung.RESERVIERT
            else None
        )
        rest = None
        if b.dauerbuchung_id is not None:
            if b.dauerbuchung_id not in rest_je_abo:
                dauer = db.get(Dauerbuchung, b.dauerbuchung_id)
                rest_je_abo[b.dauerbuchung_id] = (
                    storno_dienst.freie_absagen_rest(db, dauer) if dauer is not None else 0
                )
            rest = rest_je_abo[b.dauerbuchung_id]
        out.append(
            schema.KontoBuchung(
                id=str(b.id),
                feld_id=str(b.feld_id),
                feld_name=b.feld.name,
                beginn=b.beginn,
                ende=b.ende,
                status=b.status,
                preis=b.preis,
                pin=pin.entschluessele(b.pin_verschluesselt) if zeige_pin else None,  # type: ignore[arg-type]
                storno=schema.StornoInfo(kostenfrei=s.kostenfrei) if s else None,
                checkout_url=offene_zahlung.checkout_url if offene_zahlung else None,
                reserviert_bis=b.reserviert_bis if offene_zahlung else None,
                stornierbar=b.im_portal_stornierbar,
                abo=b.dauerbuchung_id is not None,
                freie_absagen_rest=rest,
                gutschein_modelle=sorted(
                    set(
                        db.scalars(
                            select(Gutschein.modell)
                            .join(
                                GutscheinEinloesung,
                                GutscheinEinloesung.gutschein_id == Gutschein.id,
                            )
                            .where(
                                GutscheinEinloesung.buchung_id == b.id,
                                GutscheinEinloesung.status != GutscheinEinloesung.RUECKGAENGIG,
                            )
                        )
                    )
                ),
            )
        )
    rechnungen = db.scalars(
        select(Rechnung).where(Rechnung.kunde_id == kunde.id).order_by(Rechnung.datum.desc())
    ).all()
    heute = clock.today(db)
    return schema.KontoInhalt(
        kunde_id=str(kunde.id),
        kundengruppe=kundengruppen.effektive_gruppe(db, kunde, heute).name,
        guthaben=kunde.guthaben,
        buchungen=out,
        rechnungen=[
            schema.KontoRechnung(nummer=r.nummer, datum=r.datum, brutto=r.brutto, status=r.status)
            for r in rechnungen
        ],
        rechnungskunde=kunde.rechnungskunde,
        online_buchen=kunden.darf_online_buchen(db, kunde),
        mitgliedschaft=mitgliedschaft.status(kunde, heute),
        mitglied_bis=kunde.mitglied_bis,
        antrag_am=kunde.mitglied_antrag_am,
        gutscheine=_gutscheinbestand(db, kunde, heute),
        gutschein_kaeufe=_gutscheinkaeufe(db, kunde, jetzt),
        gutschein_kaeufe_beendet=_beendete_kaeufe(db, kunde, jetzt),
        gutschein_kauf=_darf_gutschein_kaufen(db, kunde, heute),
    )


def _gutscheinbestand(db: Session, kunde: Kunde, heute: date) -> list[schema.KontoGutschein]:
    from beachhub_core.services import gutschein_kauf

    if kunde.anonymisiert_am is not None or kunde.portal_konto_id is None:
        return []
    bestand = []
    for g in db.scalars(
        select(Gutschein)
        .where(
            Gutschein.inhaber_kunde_id == kunde.id,
            Gutschein.status.in_((Gutschein.AKTIV, Gutschein.TEILWEISE_EINGELOEST)),
            Gutschein.gueltig_bis >= heute,
            Gutschein.zurueckgegeben_am.is_(None),
        )
        .order_by(Gutschein.ausgestellt_am, Gutschein.id)
    ):
        rest = None
        if g.modell == "wert":
            if g.restwert is None or g.restwert <= 0:
                continue
        else:
            verbraucht = (
                db.scalar(
                    select(func.count())
                    .select_from(GutscheinEinloesung)
                    .where(
                        GutscheinEinloesung.gutschein_id == g.id,
                        GutscheinEinloesung.status != GutscheinEinloesung.RUECKGAENGIG,
                    )
                )
                or 0
            )
            rest = g.max_einloesungen - verbraucht
            if rest <= 0:
                continue
        assert g.gueltig_bis is not None
        bestand.append(
            schema.KontoGutschein(
                code=gutschein_codes.anzeige(g.code),
                art=g.art,
                modell=g.modell,
                status=g.status,
                gueltig_bis=g.gueltig_bis,
                minuten=g.minuten,
                restwert=g.restwert,
                verbleibende_einloesungen=rest,
                gruppenhinweis=gutschein_kauf.gruppenhinweis(db, g),
            )
        )
    return bestand


def _gutscheinkaeufe(db: Session, kunde: Kunde, jetzt: datetime) -> list[schema.KontoGutscheinKauf]:
    if kunde.anonymisiert_am is not None or kunde.portal_konto_id is None:
        return []
    kaeufe = []
    for g in db.scalars(
        select(Gutschein)
        .where(
            Gutschein.art == "kauf",
            Gutschein.kaeufer_kunde_id == kunde.id,
            Gutschein.status == Gutschein.OFFEN,
            Gutschein.kauf_reserviert_bis > jetzt,
        )
        .order_by(Gutschein.ausgestellt_am, Gutschein.id)
    ):
        z = db.get(Zahlung, g.zahlung_id) if g.zahlung_id else None
        assert g.kaufpreis_brutto is not None and g.kauf_reserviert_bis is not None
        kaeufe.append(
            schema.KontoGutscheinKauf(
                id=str(g.id),
                status=g.status,
                preis=g.kaufpreis_brutto,
                reserviert_bis=g.kauf_reserviert_bis,
                checkout_url=z.checkout_url
                if z and z.kunde_id == kunde.id and z.status == Zahlung.OFFEN
                else None,
            )
        )
    return kaeufe


def _beendete_kaeufe(
    db: Session, kunde: Kunde, jetzt: datetime
) -> list[schema.KontoGutscheinKaufErgebnis]:
    if kunde.anonymisiert_am is not None or kunde.portal_konto_id is None:
        return []
    return [
        schema.KontoGutscheinKaufErgebnis(
            id=str(g.id),
            status="abgebrochen" if g.status == Gutschein.ABGEBROCHEN else "abgeschlossen",
        )
        for g in db.scalars(
            select(Gutschein)
            .where(
                Gutschein.art == "kauf",
                Gutschein.kaeufer_kunde_id == kunde.id,
                Gutschein.status != Gutschein.OFFEN,
                Gutschein.ausgestellt_am >= jetzt - timedelta(days=7),
            )
            .order_by(Gutschein.ausgestellt_am, Gutschein.id)
        )
    ]


def _darf_gutschein_kaufen(db: Session, kunde: Kunde, heute: date) -> bool:
    if kunde.anonymisiert_am is not None or kunde.portal_konto_id is None:
        return False
    if kunde.rechnungskunde and not konfiguration.hole(db, "rechnungskunden_gutscheinkauf"):
        return False
    if konfiguration.hole(db, "gutschein_modell") == "wert":
        return bool(konfiguration.hole(db, "gutschein_betraege").betraege)
    gruppe = kundengruppen.effektive_gruppe(db, kunde, heute)
    return bool(
        konfiguration.hole(
            db,
            "gutschein_preis_mitglied" if gruppe.ist_mitglied else "gutschein_preis_nichtmitglied",
        )
        > 0
    )


def baue_hallenplan(db: Session) -> hallenplan.HallenplanInhalt:
    """Betriebsplan der Halle für 7 Tage: nur bestätigte Buchungen (mit PIN-Hash), Sperren nur
    zur Information – sie schalten in der Halle nichts. Keine Personendaten."""
    jetzt = clock.now(db)
    bis = jetzt + timedelta(days=7)
    gebucht = db.scalars(
        select(Buchung)
        .where(
            Buchung.status == Buchung.BESTAETIGT,
            Buchung.beginn < bis,
            Buchung.ende > jetzt,
            Buchung.pin_hash.is_not(None),
        )
        .order_by(Buchung.beginn)
    ).all()
    gesperrt = db.scalars(
        select(Sperre).where(Sperre.beginn < bis, Sperre.ende > jetzt).order_by(Sperre.beginn)
    ).all()
    return hallenplan.HallenplanInhalt(
        gueltig_ab=jetzt,
        gueltig_bis=bis,
        felder=[
            hallenplan.PlanFeld(id=str(f.id), name=f.name, aktiv=f.aktiv)
            for f in db.scalars(select(Feld).order_by(Feld.reihenfolge))
        ],
        buchungen=[
            hallenplan.PlanBuchung(
                buchung_id=str(b.id),
                feld_id=str(b.feld_id),
                beginn=b.beginn,
                ende=b.ende,
                # Der Filter oben (Buchung.pin_hash.is_not(None)) schließt None hier aus.
                pin_hash=b.pin_hash,
            )
            for b in gebucht
        ],
        sperren=[
            hallenplan.PlanSperre(
                feld_id=str(s.feld_id) if s.feld_id else None, beginn=s.beginn, ende=s.ende
            )
            for s in gesperrt
        ],
        konfig=hallenplan.PlanKonfig(
            **{k: konfiguration.hole(db, k) for k in konfiguration.HALLEN_KONFIG}
        ),
        pin=pin.parameter(),
    )


def _inhalt(db: Session, name: str) -> dict[str, Any]:
    if name == "belegung":
        return baue_belegung(db).model_dump(mode="json")
    if name == "tarife":
        return baue_tarife(db).model_dump(mode="json")
    if name.startswith("konto:"):
        try:
            kunde = db.get(Kunde, uuid.UUID(name.split(":", 1)[1]))
        except ValueError as e:
            raise DokumentUnbekannt(name) from e
        if kunde is None:
            raise DokumentUnbekannt(name)
        return baue_konto(db, kunde).model_dump(mode="json")
    if name == hallenplan.DOKUMENT:
        return baue_hallenplan(db).model_dump(mode="json")
    raise DokumentUnbekannt(name)


def publiziere(db: Session, name: str) -> schema.Dokument:
    # Erst sperren, dann den Inhalt bauen: Ein paralleler Lauf wartet hier und liest danach den
    # Stand nach dem Commit des ersten. Andersherum bekäme ein vor der Sperre gebauter, älterer
    # Inhalt nach dem Warten die höhere Version.
    zeile = db.scalar(
        select(LesestandVersion).where(LesestandVersion.dokument == name).with_for_update()
    )
    if zeile is None:
        zeile = LesestandVersion(dokument=name, version=0)
        db.add(zeile)
        db.flush()
    inhalt = _inhalt(db, name)
    # max(bisherige Version + 1, Unixzeit in Millisekunden): Nach einer Wiederherstellung des
    # Hauptsystems aus einem Backup wäre der Zähler sonst niedriger als der Stand, den Portal/
    # Halle schon kennen, und beide verwürfen jede neue Version als version_alt (Ruling
    # Lesestand-Versionen).
    zeile.version = max(zeile.version + 1, int(time.time() * 1000))
    zeile.signiert_am = utcnow()
    zeile.geaendert = False
    # Signiert wird immer über die JSON-Darstellung (Decimal → String, datetime → ISO), genau wie
    # pruefe() sie bildet.
    entwurf = schema.Dokument(
        dokument=name,
        version=zeile.version,
        erzeugt_am=zeile.signiert_am,
        inhalt=inhalt,
        signatur="",
    )
    sig = signatur.signiere(entwurf.model_dump(mode="json", exclude={"signatur"}), _privat())
    dok = entwurf.model_copy(update={"signatur": sig})
    ordner = settings.data_dir / "lesestand"
    ordner.mkdir(parents=True, exist_ok=True)
    pfad = ordner / f"{name.replace(':', '_')}.json"
    tmp = pfad.with_suffix(".json.tmp")
    tmp.write_text(dok.model_dump_json(), encoding="utf-8")
    os.replace(tmp, pfad)  # atomar: Version im Dateiinhalt und die Datei selbst bleiben in Sync
    # Eigene, noch nicht festgeschriebene Änderungen stecken bereits in diesem Inhalt.
    db.info.get(_MARKIERT, set()).discard(name)
    db.flush()
    return dok


def markiere_geaendert(db: Session, *namen: str) -> None:
    # Jede Änderung der Belegung (Buchung, Sperre, Feld) betrifft auch den Plan der Halle.
    if "belegung" in namen and hallenplan.DOKUMENT not in namen:
        namen = (*namen, hallenplan.DOKUMENT)
    for name in namen:
        zeile = db.get(LesestandVersion, name)
        if zeile is None:
            db.add(LesestandVersion(dokument=name, version=0, geaendert=True))
        else:
            zeile.geaendert = True
    db.flush()
    db.info.setdefault(_MARKIERT, set()).update(namen)


@event.listens_for(Session, "before_commit")
def _markiere_beim_commit(db: Session) -> None:
    """Schreibt die Markierungen unmittelbar vor dem Commit noch einmal ausdrücklich.

    War `geaendert` schon gesetzt, erzeugt das ORM kein UPDATE und damit keine Zeilensperre. Der
    Verteiler könnte dann ohne diese Änderung veröffentlichen, die Markierung zurücksetzen – und
    die Buchung fehlte Portal und Halle bis zur nächsten Änderung. Der Upsert sperrt die Zeile:
    `publiziere` wartet auf den Commit oder wird danach erneut angestoßen. Erst am Ende und
    sortiert, damit Buchungsvorgänge einander nicht länger als nötig blockieren."""
    namen = db.info.pop(_MARKIERT, None)
    for name in sorted(namen or ()):
        db.execute(
            insert(LesestandVersion)
            .values(dokument=name, version=0, geaendert=True)
            .on_conflict_do_update(
                index_elements=[LesestandVersion.dokument], set_={"geaendert": True}
            )
        )


@event.listens_for(Session, "after_rollback")
def _verwirf_markierungen(db: Session) -> None:
    db.info.pop(_MARKIERT, None)


def markiere_rechnungskunden(db: Session) -> None:
    """Markiert die Konto-Dokumente aller Rechnungskunden – sie tragen online_buchen."""
    ids = db.scalars(
        select(Kunde.id).where(Kunde.rechnungskunde.is_(True), Kunde.anonymisiert_am.is_(None))
    ).all()
    if ids:
        markiere_geaendert(db, *(f"konto:{i}" for i in ids))


def markiere_abo_kunden(db: Session) -> None:
    """Markiert auch Abo-Inhaber mit inzwischen entferntem Rechnungskundenkennzeichen."""
    ids = db.scalars(
        select(Kunde.id).where(
            Kunde.anonymisiert_am.is_(None),
            Kunde.id.in_(select(Dauerbuchung.kunde_id)),
        )
    ).all()
    if ids:
        markiere_geaendert(db, *(f"konto:{i}" for i in ids))


def verarbeite_geaenderte(db: Session) -> list[str]:
    if not settings.signatur_privatschluessel_pfad.exists():
        # Einmal vorab statt erst beim ersten `publiziere()`: dort würde das breite
        # `except Exception:` unten das FileNotFoundError sonst abfangen und nur loggen,
        # wodurch die Meldung "Signaturschlüssel fehlt" in der Route nie ausgelöst würde.
        raise FileNotFoundError(
            f"Signaturschlüssel fehlt: {settings.signatur_privatschluessel_pfad}"
        )
    namen = [
        z.dokument
        for z in db.scalars(
            select(LesestandVersion).where(LesestandVersion.geaendert.is_(True))
        ).all()
    ]
    veroeffentlicht: list[str] = []
    for name in namen:
        try:
            publiziere(db, name)
            db.commit()
            veroeffentlicht.append(name)
        except DokumentUnbekannt:
            # Gelöschter Kunde oder ungültiger Name: Markierung entfernen, statt es endlos erneut
            # zu versuchen. Jeder andere Fehler (Schlüssel, Datei, Daten) behält sie unten.
            db.rollback()
            zeile = db.get(LesestandVersion, name)
            if zeile is not None:
                db.delete(zeile)
            db.commit()
        except Exception:
            # Ein einzelnes fehlerhaftes Dokument (z. B. Datei-/Signaturfehler) darf die
            # übrigen nicht blockieren; Markierung bleibt bestehen für den nächsten Lauf.
            db.rollback()
            logger.exception("Lesestand-Dokument %s konnte nicht erzeugt werden", name)
    return veroeffentlicht


def lade(name: str) -> schema.Dokument | None:
    pfad = settings.data_dir / "lesestand" / f"{name.replace(':', '_')}.json"
    return (
        schema.Dokument.model_validate_json(pfad.read_text(encoding="utf-8"))
        if pfad.exists()
        else None
    )


def pruefe(dok: schema.Dokument) -> bool:
    return signatur.pruefe(
        dok.model_dump(mode="json", exclude={"signatur"}), dok.signatur, oeffentlicher_schluessel()
    )
