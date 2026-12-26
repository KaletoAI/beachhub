from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from beachhub_portal import auth, uhr
from beachhub_portal.database import get_db
from beachhub_portal.models import Konto
from beachhub_portal.services import anfragen, gutscheine, konten, lesestand
from beachhub_portal.templating import mit_flash, render

router = APIRouter()
MAX_ANTRAEGE = 5  # je Konto und Viertelstunde


def _sauberer_name(roh: str) -> str:
    """Ohne Steuerzeichen; Leerraum zusammengefasst. Der Name steht in Mails und Belegen."""
    return " ".join("".join(z if z.isprintable() else " " for z in roh).split())


@router.get("/willkommen", response_model=None)
def willkommen_seite(request: Request, konto: Konto = Depends(auth.konto_pflicht)) -> Response:
    if konto.anzeigename:
        return RedirectResponse("/", status_code=303)
    return render(request, "willkommen.html", konto=konto)


@router.post("/willkommen", response_model=None)
def willkommen(
    request: Request,
    anzeigename: str = Form(..., max_length=100),
    konto: Konto = Depends(auth.konto_pflicht),
    db: Session = Depends(get_db),
) -> Response:
    if konto.anzeigename:
        return RedirectResponse("/", status_code=303)
    name = _sauberer_name(anzeigename)
    if not name:
        return render(
            request,
            "willkommen.html",
            konto=konto,
            status_code=400,
            fehler="Bitte gib einen Namen an.",
        )
    # Ruling Fix-Runde 1 (Item 10): keine eigene db.commit() hier – anfragen.stelle() committet
    # gleich beides (Namensänderung und Anfrage) in einer Transaktion.
    konto.anzeigename = name
    anfragen.stelle(
        db,
        typ="konto_angelegt",
        konto_id=konto.id,
        nutzlast={"email": konto.email, "anzeigename": name},
    )
    resp = RedirectResponse(auth.gemerktes_ziel(request), status_code=303)
    resp.delete_cookie(auth.ZIEL_COOKIE, path="/")
    return mit_flash(resp, f"Willkommen, {name}!")


@router.get("/konto", response_class=HTMLResponse)
def konto_seite(
    request: Request,
    meldung: str = "",
    konto: Konto = Depends(auth.konto_pflicht),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    inhalt = lesestand.konto(db, konto.kunde_id)
    return render(
        request,
        "konto.html",
        konto=konto,
        inhalt=inhalt,
        meldung=anfragen.MELDUNGEN.get(meldung),
        gutschein_verkauf=gutscheine.wird_verkauft(lesestand.tarife(db), inhalt),
    )


@router.get("/konto/mitgliedschaft", response_class=HTMLResponse)
def mitgliedschaft_seite(
    request: Request, konto: Konto = Depends(auth.konto_pflicht), db: Session = Depends(get_db)
) -> HTMLResponse:
    return render(
        request, "mitgliedschaft.html", konto=konto, inhalt=lesestand.konto(db, konto.kunde_id)
    )


@router.post("/konto/mitgliedschaft")
def mitgliedschaft_beantragen(
    hinweis_text: str = Form("", max_length=500),
    konto: Konto = Depends(auth.konto_pflicht),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Der Betreiber prüft die Angabe gegen die Vereinsverwaltung (A-KUND-4)."""
    inhalt = lesestand.konto(db, konto.kunde_id)
    zurueck = RedirectResponse("/konto/mitgliedschaft", status_code=303)
    if inhalt is None:
        return mit_flash(zurueck, "Dein Konto wird gerade eingerichtet.", "fehler")
    if inhalt.mitgliedschaft == "mitglied":
        return mit_flash(zurueck, "Du bist bereits als Mitglied freigeschaltet.")
    text = _sauberer_name(hinweis_text)
    if not text:
        return mit_flash(zurueck, "Bitte gib deine Mitgliedsnummer oder deinen Namen an.", "fehler")
    nutzlast = {"hinweis_text": text}
    db.get(Konto, konto.id, with_for_update=True)
    a = anfragen.bestehende(db, konto.id, "mitgliedschaft_beantragen", nutzlast, uhr.jetzt())
    if a is not None:
        db.commit()
    else:
        # Jeder Antrag schickt dem Betreiber eine Mail.
        auth.pruefe_rate_limit(f"mitgliedsantrag:{konto.id}", MAX_ANTRAEGE)
        a = anfragen.stelle(
            db, typ="mitgliedschaft_beantragen", konto_id=konto.id, nutzlast=nutzlast
        )
    return RedirectResponse(f"/anfrage/{a.id}", status_code=303)


@router.post("/konto/name")
def name_aendern(
    anzeigename: str = Form(..., max_length=100),
    konto: Konto = Depends(auth.konto_pflicht),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    name = _sauberer_name(anzeigename)
    ziel = RedirectResponse("/konto", status_code=303)
    if not name:
        return mit_flash(ziel, "Bitte gib einen Namen an.", "fehler")
    if name != konto.anzeigename:
        bisher = konto.anzeigename
        # Ruling Fix-Runde 1 (Item 10): siehe willkommen() – ein gemeinsamer Commit über
        # anfragen.stelle() statt eines eigenen db.commit() davor.
        konto.anzeigename = name
        anfragen.stelle(
            db,
            typ="konto_geaendert",
            konto_id=konto.id,
            nutzlast={"anzeigename": name, "bisher": bisher},
        )
    return mit_flash(ziel, "Name gespeichert.")


@router.get("/konto/loeschen", response_class=HTMLResponse)
def loeschen_seite(
    request: Request, konto: Konto = Depends(auth.konto_pflicht), db: Session = Depends(get_db)
) -> HTMLResponse:
    inhalt = lesestand.konto(db, konto.kunde_id)
    jetzt = uhr.jetzt()
    return render(
        request,
        "konto_loeschen.html",
        konto=konto,
        guthaben=inhalt.guthaben if inhalt else 0,
        gutscheine=len(inhalt.gutscheine) if inhalt else 0,
        offene_rechnungen=sum(r.status == "offen" for r in inhalt.rechnungen) if inhalt else 0,
        kommende=sum(
            b.status in ("reserviert", "bestaetigt") and b.ende > jetzt for b in inhalt.buchungen
        )
        if inhalt
        else 0,
    )


@router.post("/konto/loeschen")
def loeschen(
    konto: Konto = Depends(auth.konto_pflicht), db: Session = Depends(get_db)
) -> RedirectResponse:
    # Ruling Fix-Runde 1 (Item 10): Anfrage ohne eigenen Commit anlegen (commit=False) – erst
    # konten.loesche() schließt Anfrage und Löschung in einer gemeinsamen Transaktion ab und
    # löscht die Rechnungs-PDFs erst danach von der Platte.
    anfragen.stelle(db, typ="konto_loeschen", konto_id=konto.id, nutzlast={}, commit=False)
    konten.loesche(db, konto)
    resp = RedirectResponse("/", status_code=303)
    auth.loesche_cookie(resp)
    return mit_flash(resp, "Dein Konto ist gelöscht.")
