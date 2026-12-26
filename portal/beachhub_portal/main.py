import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import DataError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

from beachhub_portal import auth
from beachhub_portal.config import INSECURE_SECRET, pruefe_produktionsstart, settings
from beachhub_portal.routes import (
    belegung,
    buchen,
    buchungen,
    gutscheine,
    kanal,
    konto,
    oeffentlich,
    rechnungen,
    zahlung,
)
from beachhub_portal.templating import render

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger(__name__)

pruefe_produktionsstart(settings)
if settings.secret_key == INSECURE_SECRET:
    logger.warning("PORTAL_SECRET_KEY ist der Standardwert – nur für Entwicklung.")


if settings.app_env == "production" and not (settings.impressum_url and settings.datenschutz_url):
    logger.warning("PORTAL_IMPRESSUM_URL oder PORTAL_DATENSCHUTZ_URL fehlt (Pflichtangaben).")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    if settings.enable_scheduler:
        from beachhub_portal import jobs

        jobs.starte_scheduler()
    yield
    if settings.enable_scheduler:
        from beachhub_portal import jobs

        jobs.stoppe_scheduler()


app = FastAPI(
    title="Beachhub Portal", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):  # type: ignore[no-untyped-def]
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'",
        )
        if settings.cookie_secure:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        return response


class SessionCookieMiddleware(BaseHTTPMiddleware):
    """Ruling Fix-Runde 1 (Item 3): `auth.lade_sitzung` verlängert den Ablauf gleitend nur in der
    Datenbank; das Cookie im Browser behält seinen ursprünglichen `max_age` und verfiele sonst
    trotzdem fest 30 Tage nach dem ersten Login. `lade_sitzung` vermerkt eine Verlängerung in
    `request.state.sitzung_verlaengert` (Token); hier wird das Cookie dann mit frischem
    `max_age` erneut gesetzt.

    Ruling Fix-Runde 2 (Item 4): Setzt die Route selbst schon ein `bp_session`-Cookie in dieser
    Antwort (Login: neue Sitzung; Abmelden/Konto löschen: Löschung), darf das hier nicht mehr
    überschrieben werden – sonst bekäme der Browser nach einem verlängernden Request z. B. beim
    Abmelden das alte, serverseitig bereits gelöschte Token zurückgesetzt."""

    async def dispatch(self, request: Request, call_next):  # type: ignore[no-untyped-def]
        response = await call_next(request)
        token = getattr(request.state, "sitzung_verlaengert", None)
        bereits_gesetzt = any(
            c.startswith(f"{auth.COOKIE}=") for c in response.headers.getlist("set-cookie")
        )
        if token and not bereits_gesetzt:
            auth.setze_cookie(response, token)
        return response


app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(SessionCookieMiddleware)

static_dir = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> FileResponse:
    return FileResponse(static_dir / "favicon.svg", media_type="image/svg+xml")


@app.get("/health")
def health() -> JSONResponse:
    return JSONResponse({"status": "ok"})


csrf = [Depends(auth.verify_csrf)]
app.include_router(kanal.router, prefix="/core")
app.include_router(oeffentlich.router, dependencies=csrf)
app.include_router(konto.router, dependencies=csrf)
app.include_router(belegung.router, dependencies=csrf)
app.include_router(buchen.router, dependencies=csrf)
app.include_router(buchungen.router, dependencies=csrf)
app.include_router(rechnungen.router, dependencies=csrf)
app.include_router(gutscheine.router, dependencies=csrf)
app.include_router(zahlung.briefkasten_router)
app.include_router(zahlung.router, dependencies=csrf)
app.include_router(zahlung.test_router)


@app.exception_handler(StarletteHTTPException)
async def http_fehler(request: Request, exc: StarletteHTTPException) -> Response:
    if exc.status_code == 303 and exc.headers and "Location" in exc.headers:
        weiter = RedirectResponse(exc.headers["Location"], status_code=303)
        if request.method == "GET" and exc.headers["Location"] == "/anmelden":
            auth.merke_ziel(weiter, request)
        return weiter
    if request.url.path.startswith("/core/"):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
    # Eigene Texte (etwa „Link abgelaufen“) zeigen; Starlettes englische Standardtexte nicht.
    standard = exc.detail in (None, "", "Not Found", "Method Not Allowed")
    text = "Seite nicht gefunden." if standard else str(exc.detail)
    return _fehlerseite(request, exc.status_code, text)


def _fehlerseite(request: Request, status_code: int, text: str) -> Response:
    # Ohne Datenbankzugriff: Das Cookie genügt, um das richtige Menü zu zeigen.
    return render(
        request,
        "fehler.html",
        status_code=status_code,
        text=text,
        angemeldet=auth.COOKIE in request.cookies,
    )


@app.exception_handler(RequestValidationError)
async def eingabefehler(request: Request, exc: RequestValidationError) -> Response:
    if request.url.path.startswith("/core/"):
        return await request_validation_exception_handler(request, exc)
    return _fehlerseite(
        request, 422, "Eine Angabe fehlt oder ist ungültig. Bitte geh zurück und prüfe sie."
    )


@app.exception_handler(DataError)
async def datenfehler(request: Request, exc: DataError) -> Response:
    """Werte, die PostgreSQL nicht speichern kann (etwa NUL-Zeichen), sind Eingabefehler."""
    logger.warning("Ungültige Eingabe auf %s", request.url.path)
    if request.url.path.startswith("/core/"):
        return JSONResponse({"detail": "Ungültige Daten"}, status_code=400)
    return _fehlerseite(request, 400, "Eine Eingabe enthält ungültige Zeichen.")


@app.exception_handler(Exception)
async def serverfehler(request: Request, exc: Exception) -> Response:
    """Starlette protokolliert die Ausnahme selbst; hier nur eine lesbare Seite."""
    if request.url.path.startswith("/core/"):
        return JSONResponse({"detail": "Interner Fehler"}, status_code=500)
    return _fehlerseite(
        request,
        500,
        "Da ist bei uns etwas schiefgegangen. Bitte versuche es in ein paar Minuten noch einmal.",
    )
