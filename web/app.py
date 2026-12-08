"""app.py - FastAPI app factory, started by `python main.py --serve`"""

import logging
import pathlib
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from version import VERSION
from web.assistant import AssistantRunner
from web.assistant_routes import router as assistant_router
from web.auth import AccessMiddleware, AccessVerifier, PasswordMiddleware, SigningKeyClient
from web.config_store import ConfigStore
from web.db import make_engine, migrate
from web.jobs import JobRunner, LoadConfig, RunJob
from web.login import LoginThrottle, announce_setup_token
from web.growth import GrowthSync
from web.growth_routes import router as growth_router
from web.library_routes import router as library_router
from web.guides_routes import router as guides_router
from web.login_routes import router as login_router
from web.health import HealthMonitor
from web.logs_routes import router as logs_router
from web.lookups import Lookups
from web.new_request_routes import router as new_request_router
from web.posters import PosterCache
from web.playback import PlaybackSync
from web.playback_routes import router as playback_router
from web.routes import error_page, router
from web.webhooks import api_key
from web.webhooks import router as webhook_router
from web.scheduler import Scheduler
from web.config_api import router as config_api_router
from web.connection_routes import router as connection_router
from web.rule_routes import router as rule_router
from web.settings_routes import router as settings_router
from web.stats import StatsSync
from web.stats_routes import router as stats_router
from web.status_routes import router as status_router
from web.secret_box import SecretBox
from web.security import SecurityMiddleware
from web.settings import WebSettings, load_web_settings

logger = logging.getLogger(__name__)

WEB_DIR = pathlib.Path(__file__).parent


def wants_page(request: Request) -> bool:
    """a browser asking for a page, not the json api or the webhook"""
    path = request.url.path
    return not path.startswith(("/api/", "/webhooks/")) and "text/html" in request.headers.get("accept", "")


def add_error_pages(app: FastAPI) -> None:
    """errors on pages render as a page saying why with a way back, not fastapi's json"""

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, e: StarletteHTTPException) -> Response:
        if not wants_page(request):
            return await http_exception_handler(request, e)
        detail = e.detail if isinstance(e.detail, str) and e.detail != HTTPStatus(e.status_code).phrase else ""
        if e.status_code == 404 and not detail:
            detail = "There's no such page, or what it showed was deleted."
        return error_page(request, e.status_code, detail)

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, e: RequestValidationError) -> Response:
        if not wants_page(request):
            return await request_validation_exception_handler(request, e)
        problems = "; ".join(
            f"{'.'.join(str(p) for p in error['loc'][1:]) or 'request'}: {error['msg']}" for error in e.errors()
        )
        return error_page(request, 422, f"Some of the address isn't valid ({problems}).")

    @app.exception_handler(OverflowError)
    async def too_large(request: Request, e: OverflowError) -> Response:
        # an id too large for sqlite can't exist
        if wants_page(request):
            return error_page(request, 404, "There's no such page.")
        return JSONResponse({"detail": "Not Found"}, status_code=404)


def create_app(
    settings: WebSettings | None = None,
    keys: SigningKeyClient | None = None,
    run_job: RunJob | None = None,
    load_config: LoadConfig | None = None,
    run_scheduler: bool = True,
    lookups: Lookups | None = None,
    assistant_client: Callable[[str], Any] | None = None,
) -> FastAPI:
    """keys, run_job, load_config and lookups replace the team's signing keys, the real
    jobs, the stored config jobs run with and the *arr/plex data the settings pages use
    in tests (assistant_client the Anthropic client for an api key), which also leave the scheduler, stats/playback/growth syncs and health checks off and call tick()"""
    settings = settings or load_web_settings()
    engine = make_engine(settings.database_path)
    store = ConfigStore(engine, SecretBox(settings.secret_key))
    load_config = load_config or store.load_settings
    runner = JobRunner(
        engine, run_job, load_config, settings.allow_remover_apply, store.web_defaults
    )
    scheduler = Scheduler(engine, runner)
    stats = StatsSync(engine, store.load_settings)
    playback = PlaybackSync(engine, store.load_settings)
    growth = GrowthSync(engine, store.load_settings)
    health = HealthMonitor(engine, store.load_settings, runner)
    assistant = AssistantRunner(engine, load_config, assistant_client)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        migrate(engine)
        api_key(engine)  # generated on the first start, like the *arrs
        if settings.auth_mode == "password":
            announce_setup_token(engine)  # until there's a login
        runner.start()
        assistant.start()
        if run_scheduler:
            scheduler.start()
            stats.start()
            playback.start()
            growth.start()
            health.start()
        if settings.auth_mode == "password":
            sign_in = "sign-in with the app's password"
        else:
            sign_in = f"access team {settings.team_domain}, {len(settings.allowed_emails)} allowed emails"
        logger.info(
            "WEB\t Started Helperr %s, %s, applying remover plans %s",
            VERSION,
            sign_in,
            "allowed" if settings.allow_remover_apply else "off",
        )
        yield
        if run_scheduler:
            health.stop()
            growth.stop()
            playback.stop()
            stats.stop()
            scheduler.stop()
        assistant.stop()
        runner.stop()
        engine.dispose()

    # no interactive api docs, they'd be one more surface to protect
    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.engine = engine
    app.state.runner = runner
    app.state.scheduler = scheduler
    app.state.stats = stats
    app.state.playback = playback
    app.state.growth = growth
    app.state.health = health
    app.state.assistant = assistant
    app.state.load_config = load_config
    app.state.store = store
    app.state.lookups = lookups or Lookups()
    app.state.posters = PosterCache(settings.database_path.parent / "posters")
    app.state.auth_mode = settings.auth_mode
    app.state.login_throttle = LoginThrottle()
    app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")
    app.include_router(router)
    app.include_router(settings_router)
    app.include_router(connection_router)
    app.include_router(config_api_router)
    app.include_router(login_router)
    app.include_router(guides_router)
    app.include_router(assistant_router)
    # last of the settings pages: /settings/{arr} would catch /settings/trash
    app.include_router(rule_router)
    app.include_router(webhook_router)
    # before stats: /requests/new is its own page
    app.include_router(new_request_router)
    app.include_router(stats_router)
    app.include_router(growth_router)
    app.include_router(library_router)
    app.include_router(status_router)
    app.include_router(playback_router)
    app.include_router(logs_router)
    add_error_pages(app)
    # added last runs first: security headers wrap the access check, so 403s get them too
    if settings.auth_mode == "password":
        app.add_middleware(PasswordMiddleware, engine=engine)
    else:
        app.add_middleware(AccessMiddleware, verifier=AccessVerifier(settings, keys))
    app.add_middleware(SecurityMiddleware)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app
