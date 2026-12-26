"""Buchen mit Folgeslots und die Warteseite bis zur Antwort des Hauptsystems (Task 12)."""

import uuid
from datetime import datetime
from urllib.parse import urlencode

from beachhub_shared import kanal
from beachhub_shared.zeit import BERLIN, lokales_datum
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from beachhub_portal import auth, uhr
from beachhub_portal.database import get_db
from beachhub_portal.models import Anfrage, Konto
from beachhub_portal.services import anfragen, gutscheine, lesestand, slots
from beachhub_portal.services import tarife as tarif_dienst
from beachhub_portal.templating import mit_flash, render

router = APIRouter()
# Buchungen mit Gutscheincode je Adresse und Viertelstunde (A-GUT-7). Fehlversuche je Konto
# zählt zusätzlich das Hauptsystem.
MAX_CODES_JE_IP = 20


def _zeitpunkt(wert: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(wert)
        if dt.tzinfo is None:
            return None
        # slots.folge/tages_slots wandeln jeden Zeitpunkt über lokales_datum() in die lokale
        # Zeitzone um; nahe den Grenzen des datetime-Bereichs (Jahr 1/9999) wirft diese Umrechnung
        # OverflowError statt eines der beiden anderen, hier schon behandelten Fehler. Hier schon
        # denselben Umrechnungsschritt versuchen, statt das erst 500 werden zu lassen.
        dt.astimezone(BERLIN)
    except (ValueError, OverflowError):
        return None
    return dt


def _buchen_url(feld: str, beginn: datetime | str) -> str:
    roh = beginn if isinstance(beginn, str) else beginn.isoformat()
    return "/buchen?" + urlencode({"feld": feld, "beginn": roh})


def _erneut(a: Anfrage) -> str | None:
    """Scheiterte die Buchung nur am Gutschein, zurück zum selben Termin."""
    grund = str((a.antwort_json or {}).get("grund") or "")
    if a.typ != "buchung_anfragen" or "gutschein" not in grund:
        return None
    return _buchen_url(str(a.nutzlast_json["feld_id"]), str(a.nutzlast_json["beginn"]))


@router.get("/buchen", response_class=HTMLResponse)
def buchen_seite(
    request: Request,
    feld: str = "",
    beginn: str = "",
    konto: Konto | None = Depends(auth.konto_optional),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    b = lesestand.belegung(db)
    start = _zeitpunkt(beginn)
    f = slots.feld(b, feld) if b else None
    folge = slots.folge(b, feld, start, uhr.jetzt()) if (b and f and start) else []
    if not folge or b is None or f is None or start is None:
        return render(request, "buchen.html", konto=konto, status_code=409, nicht_frei=True)
    inhalt = lesestand.konto(db, konto.kunde_id) if konto else None
    t = lesestand.tarife(db)
    gruppe = tarif_dienst.gruppe_am(t, inhalt, lokales_datum(start))
    optionen = [
        {
            "ende": s.ende,
            "preis": (
                tarif_dienst.preis(t, feld, folge[: i + 1], gruppe) if t and gruppe else None
            ),
        }
        for i, s in enumerate(folge)
    ]
    resp = render(
        request,
        "buchen.html",
        konto=konto,
        guthaben=inhalt.guthaben if inhalt else None,
        einrichtung=konto is not None and inhalt is None,
        rechnungskunde=inhalt is not None and not inhalt.online_buchen,
        gutscheine=inhalt.gutscheine if inhalt else [],
        feld=f,
        beginn=start,
        optionen=optionen,
        storno_frist=b.storno_frist_stunden,
    )
    if konto is None:
        auth.merke_ziel(resp, request)
    return resp


@router.post("/buchen")
def buchen(
    request: Request,
    feld: str = Form(...),
    beginn: str = Form(...),
    ende: str = Form(...),
    codes: str = Form("", max_length=1000),
    gutschein: list[str] = Form(default=[]),
    konto: Konto = Depends(auth.konto_pflicht),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    b = lesestand.belegung(db)
    start, schluss = _zeitpunkt(beginn), _zeitpunkt(ende)
    folge = slots.folge(b, feld, start, uhr.jetzt()) if (b and start) else []
    if start is None or schluss is None or schluss not in [s.ende for s in folge]:
        return mit_flash(
            RedirectResponse("/", status_code=303),
            "Der Termin ist nicht mehr frei. Bitte wähle einen anderen.",
            "fehler",
        )
    gutschein_codes = gutscheine.lese_codes(codes, gutschein)
    if gutschein_codes is None:
        return mit_flash(
            RedirectResponse(_buchen_url(feld, start), status_code=303),
            f"Bitte prüfe die Gutscheincodes. Möglich sind höchstens {gutscheine.MAX_CODES}, "
            "getrennt durch Kommas.",
            "fehler",
        )
    if gutschein_codes:
        auth.pruefe_rate_limit(f"gutschein-ip:{auth.client_ip(request)}", MAX_CODES_JE_IP)
    nutzlast = {
        "feld_id": feld,
        "beginn": start.isoformat(),
        "ende": schluss.isoformat(),
        "gutschein_codes": gutschein_codes,
    }
    validiert = kanal.BuchungAnfragen.model_validate(nutzlast).model_dump(mode="json")
    # Konto-Zeile sperren, solange auf ein Duplikat geprüft und ggf. angelegt wird: Zwei
    # gleichzeitige Doppelklick-POSTs serialisieren sich hier; der zweite wartet auf die Sperre
    # und sieht danach (READ COMMITTED) die vom ersten bereits committete neue Anfrage.
    db.get(Konto, konto.id, with_for_update=True)
    bestehende = anfragen.bestehende(db, konto.id, "buchung_anfragen", validiert, uhr.jetzt())
    if bestehende is not None:
        db.commit()  # Sperre freigeben, auch wenn nichts geschrieben wurde.
        return RedirectResponse(f"/anfrage/{bestehende.id}?weiter=1", status_code=303)
    a = anfragen.stelle(db, typ="buchung_anfragen", konto_id=konto.id, nutzlast=nutzlast)
    return RedirectResponse(f"/anfrage/{a.id}?weiter=1", status_code=303)


def _eigene(db: Session, anfrage_id: uuid.UUID, konto: Konto) -> Anfrage:
    a = db.get(Anfrage, anfrage_id)
    if a is None or a.konto_id != konto.id:
        raise HTTPException(status_code=404)
    return a


def _stand(db: Session, a: Anfrage, konto: Konto, weiter: bool, zurueck: bool) -> anfragen.Stand:
    b = lesestand.belegung(db)
    return anfragen.stand(
        db,
        a,
        konto.kunde_id,
        uhr.jetzt(),
        weiter=weiter,
        zurueck=zurueck,
        hinweis_sekunden=b.antwort_hinweis_sekunden if b else 120,
    )


@router.get("/anfrage/{anfrage_id}", response_model=None)
def anfrage_seite(
    request: Request,
    anfrage_id: uuid.UUID,
    weiter: int = 0,
    zurueck: int = 0,
    konto: Konto = Depends(auth.konto_pflicht),
    db: Session = Depends(get_db),
) -> Response:
    """`weiter`: gleich zur Bezahlseite. `zurueck`: Der Kunde kommt gerade von dort."""
    a = _eigene(db, anfrage_id, konto)
    st = _stand(db, a, konto, bool(weiter), bool(zurueck))
    if st.ziel:
        return RedirectResponse(st.ziel, status_code=303)
    stand_url = f"/anfrage/{a.id}/stand" + (
        "?zurueck=1" if zurueck else "?weiter=1" if weiter else ""
    )
    return render(
        request,
        "anfrage.html",
        konto=konto,
        stand=st,
        stand_url=stand_url,
        zurueck=bool(zurueck),
        rechnung=a.typ == "rechnung_anfordern",
        typ=a.typ,
        erneut=_erneut(a),
    )


@router.get("/anfrage/{anfrage_id}/stand")
def anfrage_stand(
    anfrage_id: uuid.UUID,
    weiter: int = 0,
    zurueck: int = 0,
    konto: Konto = Depends(auth.konto_pflicht),
    db: Session = Depends(get_db),
) -> dict[str, str | None]:
    st = _stand(db, _eigene(db, anfrage_id, konto), konto, bool(weiter), bool(zurueck))
    return {"zustand": st.zustand, "text": st.text, "ziel": st.ziel}
