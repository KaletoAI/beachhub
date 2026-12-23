import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

from beachhub_core.auth import verify_csrf
from beachhub_core.config import settings
from beachhub_core.routes import (
    admin_auth,
    belegung,
    dashboard,
    gutscheine,
    hall,
    kunden,
    postausgang,
    rechnungen,
    stammdaten,
    system,
)
from beachhub_core.services import storno as _storno  # noqa: F401 – verdrahtet Hooks beim Start
from beachhub_core.templating import render

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger(__name__)

if settings.has_insecure_defaults:
    if settings.app_env == "production":
        raise RuntimeError("Start verweigert: SECRET_KEY/PIN_SCHLUESSEL sind Standardwerte.")
    logger.warning("SECRET_KEY/PIN_SCHLUESSEL sind unsichere Standardwerte – nur für Entwicklung.")

if settings.app_env == "production" and settings.produktionsfehler:
    raise RuntimeError("Start verweigert: " + "; ".join(settings.produktionsfehler))


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    if settings.enable_scheduler:
        from beachhub_core import jobs

        jobs.starte_scheduler()
    kanal_instanz = None
    if settings.enable_kanal and settings.portal_url:
        from beachhub_core import kanal

        kanal_instanz = kanal.Kanal(kanal.baue_client())
        kanal_instanz.starte()
    yield
    if kanal_instanz is not None:
        kanal_instanz.stoppe()
    if settings.enable_scheduler:
        from beachhub_core import jobs

        jobs.stoppe_scheduler()


app = FastAPI(title="Beachhub Hauptsystem", docs_url=None, redoc_url=None, lifespan=lifespan)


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


app.add_middleware(SecurityHeadersMiddleware)

static_dir = Path(__file__).resolve().parent / "static"
static_dir.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> FileResponse:
    """Browser fragen diesen festen Pfad an, auch wenn die Seite ein Symbol verlinkt.
    Ohne die Route stünde in jedem Log ein 404."""
    return FileResponse(static_dir / "favicon.svg", media_type="image/svg+xml")


csrf = [Depends(verify_csrf)]
app.include_router(admin_auth.router, prefix="/admin", dependencies=csrf)
app.include_router(dashboard.router, prefix="/admin", dependencies=csrf)
app.include_router(stammdaten.router, prefix="/admin", dependencies=csrf)
app.include_router(kunden.router, prefix="/admin", dependencies=csrf)
app.include_router(belegung.router, prefix="/admin", dependencies=csrf)
app.include_router(rechnungen.router, prefix="/admin", dependencies=csrf)
app.include_router(gutscheine.router, prefix="/admin", dependencies=csrf)
app.include_router(system.router, prefix="/admin", dependencies=csrf)
app.include_router(postausgang.router, prefix="/admin", dependencies=csrf)
app.include_router(hall.router)  # eigener Token statt Admin-Session/CSRF


_FEHLERSEITEN = {
    403: ("Das ist hier nicht erlaubt", "Ihr Zugang darf nur lesen, oder die Seite war veraltet."),
    404: ("Seite nicht gefunden", "Der Link ist veraltet oder der Eintrag existiert nicht mehr."),
    422: ("Angaben unvollständig", "Eine Eingabe fehlt oder ist ungültig. Bitte erneut versuchen."),
    429: ("Zu viele Versuche", "Bitte warten Sie 15 Minuten und melden Sie sich dann erneut an."),
}


def _fehlerseite(request: Request, status: int) -> Response:
    titel, text = _FEHLERSEITEN.get(
        status, ("Das hat nicht geklappt", "Bitte versuchen Sie es noch einmal.")
    )
    antwort = render(request, "fehler.html", titel=titel, text=text)
    antwort.status_code = status
    return antwort


def _ist_verwaltung(request: Request) -> bool:
    return request.url.path == "/admin" or request.url.path.startswith("/admin/")


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException) -> Response:
    if exc.status_code == 303 and exc.headers and "Location" in exc.headers:
        return RedirectResponse(exc.headers["Location"], status_code=303)
    if _ist_verwaltung(request):
        return _fehlerseite(request, exc.status_code)
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)


@app.exception_handler(RequestValidationError)
async def eingabefehler(request: Request, exc: RequestValidationError) -> Response:
    if _ist_verwaltung(request):
        return _fehlerseite(request, 422)
    return JSONResponse({"detail": jsonable_encoder(exc.errors())}, status_code=422)


@app.get("/health")
def health() -> JSONResponse:
    return JSONResponse({"status": "ok"})
