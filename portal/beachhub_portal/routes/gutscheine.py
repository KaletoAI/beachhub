"""Eigene Gutscheine und Gutscheinkauf (A-GUT-1a, A-GUT-8)."""

from decimal import Decimal, InvalidOperation

from beachhub_shared import kanal
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from beachhub_portal import auth, uhr
from beachhub_portal.database import get_db
from beachhub_portal.models import Konto
from beachhub_portal.routes.oeffentlich import EMAIL_MUSTER
from beachhub_portal.services import anfragen, gutscheine, lesestand
from beachhub_portal.templating import mit_flash, render

router = APIRouter()
# Je Konto und Viertelstunde: Jeder Kaufwunsch öffnet eine Sitzung beim Zahlungsanbieter.
MAX_KAUFWUENSCHE = 10


@router.get("/gutscheine", response_class=HTMLResponse)
def gutscheine_seite(
    request: Request,
    meldung: str = "",
    konto: Konto = Depends(auth.konto_pflicht),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    inhalt = lesestand.konto(db, konto.kunde_id)
    t = lesestand.tarife(db)
    jetzt = uhr.jetzt()
    angebot = t.gutschein_angebot if t and gutscheine.wird_verkauft(t, inhalt) else None
    return render(
        request,
        "gutscheine.html",
        konto=konto,
        inhalt=inhalt,
        meldung=anfragen.MELDUNGEN.get(meldung),
        angebot=angebot if inhalt else None,
        preis=gutscheine.preis(angebot, inhalt) if angebot and inhalt else None,
        offene=[
            k
            for k in (inhalt.gutschein_kaeufe if inhalt else [])
            if k.reserviert_bis > jetzt and anfragen.gueltige_checkout_url(k.checkout_url)
        ],
    )


@router.post("/gutscheine/kaufen")
def kaufen(
    betrag: str = Form("", max_length=20),
    empfaenger_email: str = Form("", max_length=200),
    konto: Konto = Depends(auth.konto_pflicht),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    def fehler(text: str) -> RedirectResponse:
        antwort: RedirectResponse = mit_flash(
            RedirectResponse("/gutscheine", status_code=303), text, "fehler"
        )
        return antwort

    inhalt = lesestand.konto(db, konto.kunde_id)
    t = lesestand.tarife(db)
    if inhalt is None or t is None or not gutscheine.wird_verkauft(t, inhalt):
        return fehler("Gutscheine werden gerade nicht angeboten.")
    assert t.gutschein_angebot is not None
    nutzlast: dict[str, object] = {}
    if t.gutschein_angebot.modell == "wert":
        try:
            wert = Decimal(betrag)
        except InvalidOperation:
            return fehler("Bitte wähle einen Betrag.")
        if not wert.is_finite() or wert not in t.gutschein_angebot.betraege:
            return fehler("Bitte wähle einen Betrag.")
        nutzlast["betrag"] = wert
    email = auth.normalisiere_email(empfaenger_email)
    if email:
        if not EMAIL_MUSTER.fullmatch(email):
            return fehler("Bitte prüfe die E-Mail-Adresse des Beschenkten.")
        nutzlast["empfaenger_email"] = email
    validiert = kanal.GutscheinKaufen.model_validate(nutzlast).model_dump(mode="json")
    # Doppelklick-Schutz wie beim Buchen: Konto-Zeile sperren, bis die Anfrage angelegt ist.
    db.get(Konto, konto.id, with_for_update=True)
    bestehende = anfragen.bestehende(db, konto.id, "gutschein_kaufen", validiert, uhr.jetzt())
    if bestehende is not None:
        db.commit()
        return RedirectResponse(f"/anfrage/{bestehende.id}?weiter=1", status_code=303)
    auth.pruefe_rate_limit(f"gutscheinkauf:{konto.id}", MAX_KAUFWUENSCHE)
    a = anfragen.stelle(db, typ="gutschein_kaufen", konto_id=konto.id, nutzlast=nutzlast)
    return RedirectResponse(f"/anfrage/{a.id}?weiter=1", status_code=303)
