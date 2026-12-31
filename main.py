"""OpenFPL Scout AI Team API with official FPL data and guarded stat enrichment."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import pathlib
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Callable, Literal, Mapping, Optional

import aiofiles
from fastapi import Depends, FastAPI, HTTPException, Path, Query
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from src import admin as admin_api
from src.auth import verify_api_key
from src.lineup import lineup_as_picked, optimize_lineup
from src.logger import get_logger
from src.models import (
    APICatalogModel,
    OfficialFPLCollectionModel,
    OfficialFPLItemModel,
    PlayerPointsModel,
    ResponseModel,
    TeamRatingModel,
)
from src.observability import (
    MetricsMiddleware,
    RequestMetrics,
    install_log_buffer,
    route_resolver_for,
)
from src.official_fpl import OfficialFPLAPIError, OfficialFPLNotFoundError
from src.scout import FPLScout, InferenceError
from src.team_rating import rate_manager_team
from src.transfers import clubs_over_limit, suggest_transfers
from src.utils import load_config
from src.version import APP_VERSION

logger = get_logger(__name__)
# Recent log records for the owner dashboard (in memory, this instance only).
log_buffer = install_log_buffer()

config = load_config("config/config.yaml")
scout: FPLScout


def _is_production_environment(
    environment: Optional[Mapping[str, str]] = None,
) -> bool:
    """Return whether public developer tooling should be restricted."""
    values = os.environ if environment is None else environment
    configured_environment = values.get("OPENFPL_ENV", "").strip().lower()
    return configured_environment in {"prod", "production"} or bool(
        values.get("K_SERVICE")
    )


def _documentation_config(is_production: bool) -> dict[str, Optional[str]]:
    """Configure one production docs UI while retaining local Swagger tooling."""
    return {
        "docs_url": None if is_production else "/docs",
        "redoc_url": "/redoc",
        "openapi_url": "/openapi.json",
        "swagger_ui_oauth2_redirect_url": (
            None if is_production else "/docs/oauth2-redirect"
        ),
    }


def _documentation_links(is_production: bool) -> dict[str, str]:
    """Return the documentation links advertised by the API catalog."""
    if is_production:
        return {"redoc": "/redoc"}
    return {
        "swagger": "/docs",
        "redoc": "/redoc",
        "openapi": "/openapi.json",
    }


IS_PRODUCTION = _is_production_environment()
AUTHENTICATION_REQUIRED = [Depends(verify_api_key)]

OPENAPI_TAGS = [
    {
        "name": "Service",
        "description": "API discovery, documentation links, and service health.",
    },
    {
        "name": "Scout AI",
        "description": (
            "AI Scout Team predictions, optimized squads, and manager team ratings "
            "from a four-model ensemble."
        ),
    },
    {
        "name": "Official FPL · Gameweeks",
        "description": "Mapped event deadlines, scores, and current-season state.",
    },
    {
        "name": "Official FPL · Teams",
        "description": "Mapped official clubs and strength ratings.",
    },
    {
        "name": "Official FPL · Players",
        "description": "Mapped player identities, availability, prices, and history.",
    },
    {
        "name": "Official FPL · Fixtures",
        "description": "Mapped fixtures, opponents, scores, and difficulty ratings.",
    },
    {
        "name": "Official FPL · Managers",
        "description": "Public manager profiles, season history, picks, and transfers.",
    },
    {
        "name": "Official FPL · Leagues & Cups",
        "description": "Classic and head-to-head standings, matches, and cup state.",
    },
    {
        "name": "Official FPL · Reference & Rankings",
        "description": "Regions, set-piece notes, winners, and official rankings.",
    },
]


@asynccontextmanager
async def lifespan(app: FastAPI):
    global scout
    logger.info("Initializing application with official FPL as the primary source")
    scout = FPLScout(config)
    logger.info("FPLScout initialized and ready")
    yield
    logger.info("Shutting down application")


app = FastAPI(
    title="OpenFPL Scout AI Team API",
    description=(
        "Free AI Scout Team predictions using official Fantasy Premier League data with "
        "guarded historical-stat enrichment"
    ),
    version=APP_VERSION,
    lifespan=lifespan,
    openapi_tags=OPENAPI_TAGS,
    **_documentation_config(IS_PRODUCTION),
)

# The app's ~800-player list is ~540KB of JSON and gzips to ~45KB; on a phone
# that download used to hold up the squad prediction.
app.add_middleware(GZipMiddleware, minimum_size=1024)

# Per-route request counts and latencies for the owner dashboard. A pure ASGI
# middleware, so responses (including HEAD and gzip) pass through untouched.
request_metrics = RequestMetrics()
app.add_middleware(
    MetricsMiddleware,
    metrics=request_metrics,
    route_resolver=route_resolver_for(app),
)

# Registered here so the display font and the logo are labelled right whatever
# table the Python build carries; the slim image has no /etc/mime.types.
mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("image/webp", ".webp")

# Sent with the page and every /static file. Without it, browsers guess how
# long to reuse a file from its Last-Modified date, and a phone could keep a
# previous deploy's CSS and JS for days beside the new page. A kept copy is
# still reused, after a quick 304 check against its ETag.
NO_CACHE_HEADERS = {"Cache-Control": "no-cache"}


# The owner dashboard must never render inside another site's frame: its
# live controls could otherwise be clickjacked while a remembered token is
# signed in.
NO_FRAMING_HEADERS = {
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
}


class RevalidatingStaticFiles(StaticFiles):
    """Static files that browsers check with the server before reusing."""

    cache_headers: Mapping[str, str] = NO_CACHE_HEADERS

    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers.update(self.cache_headers)
        return response

    async def get_response(self, path: str, scope: Any) -> Response:
        response = await super().get_response(path, scope)
        if path.replace("\\", "/").lstrip("/").startswith("admin/"):
            response.headers.update(NO_FRAMING_HEADERS)
        return response


class CachedAssetFiles(RevalidatingStaticFiles):
    """Images that browsers reuse for a day before checking again.

    Logos and icons are linked on every page and rarely change, so a repeat
    visit skips even the revalidation round trip. A replaced image reaches
    everyone within a day; give it a new file name to show it at once.
    """

    cache_headers = {"Cache-Control": "public, max-age=86400"}


app.mount("/static", RevalidatingStaticFiles(directory="static"), name="static")
app.mount("/assets", CachedAssetFiles(directory="assets"), name="assets")


def _uses_bearer_auth(dependency) -> bool:
    if dependency.call is verify_api_key:
        return True
    return any(_uses_bearer_auth(item) for item in dependency.dependencies)


def _api_catalog():
    """Build the catalog from registered routes so it cannot drift from OpenAPI."""
    descriptions = {item["name"]: item["description"] for item in OPENAPI_TAGS}
    groups = []
    for tag in (item["name"] for item in OPENAPI_TAGS):
        endpoints = []
        for route in app.routes:
            if not isinstance(route, APIRoute) or tag not in route.tags:
                continue
            if not route.include_in_schema:
                continue
            methods = sorted(method for method in route.methods if method != "HEAD")
            endpoints.append(
                {
                    "methods": methods,
                    "path": route.path,
                    "summary": route.summary or route.name.replace("_", " ").title(),
                    "authentication": (
                        "bearer" if _uses_bearer_auth(route.dependant) else "public"
                    ),
                    "source": "official-fpl"
                    if tag.startswith("Official FPL") or tag == "Scout AI"
                    else "openfpl",
                }
            )
        if endpoints:
            groups.append(
                {
                    "name": tag,
                    "description": descriptions[tag],
                    "endpoints": sorted(
                        endpoints, key=lambda item: (item["path"], item["methods"])
                    ),
                }
            )
    return groups


# The page links its stylesheet and script by content, so a deploy's page never
# runs beside an older copy of either that a browser kept from before the
# no-cache header existed.
VERSIONED_ASSETS = ("/static/style.css", "/static/script.js", "/static/festive.css")
ADMIN_VERSIONED_ASSETS = ("/static/admin/admin.css", "/static/admin/admin.js")


@lru_cache(maxsize=None)
def _asset_version(path: str) -> str:
    content = pathlib.Path(path.lstrip("/")).read_bytes()
    return hashlib.sha256(content).hexdigest()[:12]


def _with_asset_versions(page: str, assets=VERSIONED_ASSETS) -> str:
    for path in assets:
        try:
            version = _asset_version(path)
        except OSError:
            logger.warning("Could not version %s; linking it unversioned", path)
            continue
        page = page.replace(f'"{path}"', f'"{path}?v={version}"')
    return page


# Uptime monitors, link checkers and crawlers often send HEAD. FastAPI's
# @app.get answers it with 405, unlike the /static and /assets mounts, so the
# site's root pages accept it explicitly; uvicorn then sends headers only.
PAGE_METHODS = ["GET", "HEAD"]


@app.api_route(
    "/", methods=PAGE_METHODS, response_class=HTMLResponse, include_in_schema=False
)
async def serve_index():
    """Serve the OpenFPL web application."""
    try:
        async with aiofiles.open("static/index.html", "r") as file:
            page = _with_asset_versions(await file.read())
        return HTMLResponse(content=page, headers=NO_CACHE_HEADERS)
    except FileNotFoundError as error:
        raise HTTPException(
            status_code=404, detail="static/index.html not found"
        ) from error
    except OSError as error:
        logger.exception("Failed to read index.html")
        raise HTTPException(
            status_code=500, detail="Failed to read index.html"
        ) from error


# The owner's private dashboard. The page itself holds no data: it asks for a
# bearer token and reads everything from the protected /api/admin routes.
ADMIN_PAGE_HEADERS = {
    **NO_CACHE_HEADERS,
    **NO_FRAMING_HEADERS,
    "X-Robots-Tag": "noindex, nofollow",
}


@app.api_route(
    "/admin", methods=PAGE_METHODS, response_class=HTMLResponse, include_in_schema=False
)
async def serve_admin():
    """Serve the private owner dashboard (token-gated in the browser)."""
    if not admin_api.admin_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    try:
        async with aiofiles.open("static/admin/index.html", "r") as file:
            page = _with_asset_versions(await file.read(), ADMIN_VERSIONED_ASSETS)
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail="Not Found") from error
    return HTMLResponse(content=page, headers=ADMIN_PAGE_HEADERS)


SITE_URL = os.getenv("OPENFPL_SITE_URL", "https://openfpl.kassem.dev").rstrip("/")

ROBOTS_TXT = f"""User-agent: *
Allow: /
Disallow: /docs
Disallow: /redoc
Disallow: /openapi.json

Sitemap: {SITE_URL}/sitemap.xml
"""

# /api returns JSON, so the sitemap lists only the two indexable HTML pages.
SITEMAP_PATHS = ("/", "/static/report/index.html")


@app.api_route(
    "/robots.txt",
    methods=PAGE_METHODS,
    response_class=PlainTextResponse,
    include_in_schema=False,
)
async def serve_robots() -> PlainTextResponse:
    """Serve robots.txt so crawlers index the app but skip the API consoles."""
    return PlainTextResponse(
        content=ROBOTS_TXT, headers={"Cache-Control": "public, max-age=86400"}
    )


@app.api_route("/sitemap.xml", methods=PAGE_METHODS, include_in_schema=False)
async def serve_sitemap() -> Response:
    """Serve a sitemap covering the app and the technical report."""
    entries = "".join(
        f"<url><loc>{SITE_URL}{path}</loc>"
        f"<changefreq>{'daily' if path == '/' else 'monthly'}</changefreq>"
        f"<priority>{'1.0' if path == '/' else '0.6'}</priority></url>"
        for path in SITEMAP_PATHS
    )
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{entries}</urlset>"
    )
    return Response(
        content=body,
        media_type="application/xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


# Browsers, crawlers and iOS request these root paths whatever the page links,
# so they get the site icon instead of a 404.
FAVICON_PATH = "assets/favicon.ico"
APPLE_TOUCH_ICON_PATH = "assets/apple-touch-icon-predictive-lion-frameless.png"
ICON_CACHE_HEADERS = {"Cache-Control": "public, max-age=604800"}
APPLE_TOUCH_ICON_VARIANT = re.compile(r"(\d+x\d+)?(-?precomposed)?")


@app.api_route("/favicon.ico", methods=PAGE_METHODS, include_in_schema=False)
async def serve_favicon() -> FileResponse:
    """Serve the 16-48 px site icon browsers request by default."""
    return FileResponse(
        FAVICON_PATH, media_type="image/x-icon", headers=ICON_CACHE_HEADERS
    )


@app.api_route("/apple-touch-icon.png", methods=PAGE_METHODS, include_in_schema=False)
async def serve_apple_touch_icon() -> FileResponse:
    """Serve the 180 px home-screen icon iOS requests by default."""
    return FileResponse(
        APPLE_TOUCH_ICON_PATH, media_type="image/png", headers=ICON_CACHE_HEADERS
    )


@app.api_route(
    "/apple-touch-icon-{variant}.png", methods=PAGE_METHODS, include_in_schema=False
)
async def serve_apple_touch_icon_variant(variant: str) -> FileResponse:
    """Serve the same icon for the sized and precomposed names iOS also tries."""
    if not APPLE_TOUCH_ICON_VARIANT.fullmatch(variant):
        raise HTTPException(status_code=404, detail="Not Found")
    return await serve_apple_touch_icon()


@app.get(
    "/api",
    response_model=APICatalogModel,
    tags=["Service"],
    summary="List the complete OpenFPL API",
    operation_id="get_api_catalog",
)
async def get_api_info():
    """Return every public and authenticated route grouped by OpenAPI tag."""
    return {
        "message": "OpenFPL — Official FPL data with guarded stat enrichment",
        "version": APP_VERSION,
        "source": "official-fpl (primary); fpl-data (optional enrichment)",
        "documentation": _documentation_links(IS_PRODUCTION),
        "tags": _api_catalog(),
    }


@app.get(
    "/api/health",
    tags=["Service"],
    summary="Check service health",
    operation_id="get_service_health",
    dependencies=AUTHENTICATION_REQUIRED,
)
async def check_health():
    """Return service and configured data-source status."""
    return {
        "status": "healthy",
        "source": "official-fpl",
        "fpl_data_enrichment": {
            "enabled": scout.fpl_data_enabled,
            "start_gameweek": scout.fpl_data_start_gameweek,
            "season": scout.fpl_data_season,
            "permission_status": scout.fpl_data_permission_status,
            "permission_pending_acknowledged": (
                scout.fpl_data_permission_acknowledged
            ),
            "remote_downloads_allowed": bool(
                getattr(scout.fpl_data_provider, "remote_download_allowed", False)
            ),
            "last_result": scout.last_data_enrichment,
        },
        "data_archive": scout.data_archive.status(),
        "models": len(scout.model_artifacts),
    }


@app.get(
    "/api/gameweeks",
    tags=["Official FPL · Gameweeks"],
    summary="List playable gameweeks",
    operation_id="get_available_gameweeks",
    dependencies=AUTHENTICATION_REQUIRED,
)
async def get_available_gameweeks():
    """Return gameweeks exposed by the official FPL event state."""
    try:
        return await run_in_threadpool(scout.official_client.available_gameweeks)
    except OfficialFPLAPIError as error:
        logger.exception("Failed to load official gameweeks")
        raise HTTPException(status_code=502, detail=str(error)) from error


async def _official_call(function: Callable[..., Any], *args, **kwargs) -> Any:
    try:
        return await run_in_threadpool(function, *args, **kwargs)
    except OfficialFPLNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except OfficialFPLAPIError as error:
        logger.exception("Official FPL data request failed")
        raise HTTPException(status_code=502, detail=str(error)) from error


def _official_collection(
    endpoint: str, results, total: Optional[int] = None
) -> OfficialFPLCollectionModel:
    return OfficialFPLCollectionModel(
        official_endpoint=endpoint,
        count=len(results),
        total=len(results) if total is None else total,
        results=results,
    )


def _official_item(endpoint: str, data: dict) -> OfficialFPLItemModel:
    return OfficialFPLItemModel(official_endpoint=endpoint, data=data)


@app.get(
    "/api/fpl/gameweeks",
    response_model=OfficialFPLCollectionModel,
    tags=["Official FPL · Gameweeks"],
    summary="Map all official FPL gameweeks",
    operation_id="get_official_fpl_gameweeks",
)
async def get_official_fpl_gameweeks():
    results = await _official_call(scout.official_client.mapped_gameweeks)
    return _official_collection("/bootstrap-static/", results)


@app.get(
    "/api/fpl/teams",
    response_model=OfficialFPLCollectionModel,
    tags=["Official FPL · Teams"],
    summary="Map all official FPL teams",
    operation_id="get_official_fpl_teams",
    dependencies=AUTHENTICATION_REQUIRED,
)
async def get_official_fpl_teams():
    results = await _official_call(scout.official_client.mapped_teams)
    return _official_collection("/bootstrap-static/", results)


@app.get(
    "/api/fpl/players",
    response_model=OfficialFPLCollectionModel,
    tags=["Official FPL · Players"],
    summary="Map and filter official FPL players",
    operation_id="get_official_fpl_players",
)
async def get_official_fpl_players(
    team_id: Optional[int] = Query(None, ge=1, description="Official FPL team ID"),
    element_type: Optional[int] = Query(
        None, ge=1, le=4, description="Position: GK=1, DEF=2, MID=3, FWD=4"
    ),
    selectable_only: bool = Query(
        False, description="Return only players currently selectable in FPL"
    ),
    status: Optional[str] = Query(
        None, min_length=1, max_length=1, description="Official availability code"
    ),
    search: Optional[str] = Query(
        None, min_length=1, description="Case-insensitive player name search"
    ),
    min_price: Optional[float] = Query(None, ge=0),
    max_price: Optional[float] = Query(None, ge=0),
    order_by: Literal[
        "id", "web_name", "price", "total_points", "selected_by_percent"
    ] = Query("id"),
    descending: bool = Query(False),
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=1000),
):
    results = await _official_call(
        scout.official_client.mapped_players,
        team_id,
        element_type,
        selectable_only,
    )
    if status is not None:
        results = [
            player
            for player in results
            if str(player.get("status") or "").casefold() == status.casefold()
        ]
    if search is not None:
        needle = search.casefold()
        results = [
            player
            for player in results
            if needle
            in " ".join(
                str(player.get(field) or "")
                for field in ("web_name", "first_name", "second_name")
            ).casefold()
        ]
    if min_price is not None:
        results = [
            player
            for player in results
            if player.get("price") is not None and player["price"] >= min_price
        ]
    if max_price is not None:
        results = [
            player
            for player in results
            if player.get("price") is not None and player["price"] <= max_price
        ]

    populated = [player for player in results if player.get(order_by) is not None]
    missing = [player for player in results if player.get(order_by) is None]
    populated.sort(
        key=lambda player: str(player[order_by]).casefold()
        if order_by == "web_name"
        else player[order_by],
        reverse=descending,
    )
    results = populated + missing
    total = len(results)
    return _official_collection(
        "/bootstrap-static/", results[offset : offset + limit], total=total
    )


@app.get(
    "/api/fpl/players/{player_id}",
    response_model=OfficialFPLItemModel,
    tags=["Official FPL · Players"],
    summary="Map one official FPL player",
    operation_id="get_official_fpl_player",
    dependencies=AUTHENTICATION_REQUIRED,
)
async def get_official_fpl_player(
    player_id: int,
):
    result = await _official_call(scout.official_client.mapped_player, player_id)
    return _official_item("/bootstrap-static/", result)


@app.get(
    "/api/fpl/players/{player_id}/history",
    response_model=OfficialFPLItemModel,
    tags=["Official FPL · Players"],
    summary="Map a player's official history and fixtures",
    operation_id="get_official_fpl_player_history",
    dependencies=AUTHENTICATION_REQUIRED,
)
async def get_official_fpl_player_history(
    player_id: int,
):
    result = await _official_call(
        scout.official_client.mapped_player_summary, player_id
    )
    return _official_item(f"/element-summary/{player_id}/", result)


@app.get(
    "/api/fpl/fixtures",
    response_model=OfficialFPLCollectionModel,
    tags=["Official FPL · Fixtures"],
    summary="Map and filter official FPL fixtures",
    operation_id="get_official_fpl_fixtures",
)
async def get_official_fpl_fixtures(
    gameweek: Optional[int] = Query(None, ge=1, le=38),
    team_id: Optional[int] = Query(None, ge=1, description="Official FPL team ID"),
    future_only: bool = Query(False, description="Return only unstarted fixtures"),
    finished: Optional[bool] = Query(
        None, description="Filter by official finished state"
    ),
):
    results = await _official_call(
        scout.official_client.mapped_fixtures,
        gameweek,
        team_id,
        future_only,
        finished,
    )
    return _official_collection("/fixtures/", results)


@app.get(
    "/api/fpl/gameweeks/status",
    response_model=OfficialFPLItemModel,
    tags=["Official FPL · Gameweeks"],
    summary="Get official event processing status",
    operation_id="get_official_fpl_event_status",
)
async def get_official_fpl_event_status():
    result = await _official_call(scout.official_client.event_status)
    return _official_item("/event-status/", dict(result))


@app.get(
    "/api/fpl/gameweeks/{gameweek}/live",
    response_model=OfficialFPLItemModel,
    tags=["Official FPL · Gameweeks"],
    summary="Get mapped live gameweek scoring",
    operation_id="get_official_fpl_live_gameweek",
    dependencies=AUTHENTICATION_REQUIRED,
)
async def get_official_fpl_live_gameweek(
    gameweek: int = Path(..., ge=1, le=38),
):
    result = await _official_call(
        scout.official_client.mapped_event_live, gameweek
    )
    return _official_item(f"/event/{gameweek}/live/", result)


@app.get(
    "/api/fpl/gameweeks/{gameweek}/live-points",
    response_model=OfficialFPLItemModel,
    tags=["Official FPL · Gameweeks"],
    summary="Get live points of players who have played",
    operation_id="get_official_fpl_live_points",
)
async def get_official_fpl_live_points(
    gameweek: int = Path(..., ge=1, le=38),
):
    """Return each played player's live points; unplayed players are omitted.

    Public and compact, for the web app's live squad scores. The full
    breakdown stays on the authenticated live endpoint.
    """
    result = await _official_call(scout.official_client.live_points, gameweek)
    return _official_item(f"/event/{gameweek}/live/", result)


@app.get(
    "/api/fpl/dream-team",
    response_model=OfficialFPLItemModel,
    tags=["Official FPL · Gameweeks"],
    summary="Get the official season dream team",
    operation_id="get_official_fpl_season_dream_team",
    dependencies=AUTHENTICATION_REQUIRED,
)
async def get_official_fpl_season_dream_team():
    result = await _official_call(scout.official_client.mapped_dream_team)
    return _official_item("/dream-team/", result)


@app.get(
    "/api/fpl/gameweeks/{gameweek}/dream-team",
    response_model=OfficialFPLItemModel,
    tags=["Official FPL · Gameweeks"],
    summary="Get an official gameweek dream team",
    operation_id="get_official_fpl_gameweek_dream_team",
    dependencies=AUTHENTICATION_REQUIRED,
)
async def get_official_fpl_gameweek_dream_team(
    gameweek: int = Path(..., ge=1, le=38),
):
    result = await _official_call(
        scout.official_client.mapped_dream_team, gameweek
    )
    return _official_item(f"/dream-team/{gameweek}/", result)


@app.get(
    "/api/fpl/fixtures/{fixture_id}/stats",
    response_model=OfficialFPLItemModel,
    tags=["Official FPL · Fixtures"],
    summary="Get mapped official fixture statistics",
    operation_id="get_official_fpl_fixture_stats",
    dependencies=AUTHENTICATION_REQUIRED,
)
async def get_official_fpl_fixture_stats(
    fixture_id: int = Path(..., ge=1),
):
    result = await _official_call(
        scout.official_client.mapped_fixture_stats, fixture_id
    )
    return _official_item(f"/fixture/{fixture_id}/stats/", result)


@app.get(
    "/api/fpl/fixtures/{fixture_id}/highlights",
    response_model=OfficialFPLItemModel,
    tags=["Official FPL · Fixtures"],
    summary="Get a fixture's FPL highlights summary",
    operation_id="get_official_fpl_fixture_highlights",
)
async def get_official_fpl_fixture_highlights(
    fixture_id: int = Path(..., ge=1),
):
    """Return a match's score and its goals, assists, cards, saves and bonus.

    Public, for the web app's fixture summaries. Each stat lists the players
    of each side by value; the Bonus Points System lists its top three.
    """
    result = await _official_call(
        scout.official_client.fixture_highlights, fixture_id
    )
    return _official_item("/fixtures/", result)


@app.get(
    "/api/fpl/managers/{entry_id}",
    response_model=OfficialFPLItemModel,
    tags=["Official FPL · Managers"],
    summary="Get a mapped public manager profile",
    operation_id="get_official_fpl_manager",
    dependencies=AUTHENTICATION_REQUIRED,
)
async def get_official_fpl_manager(entry_id: int = Path(..., ge=1)):
    result = await _official_call(scout.official_client.mapped_manager, entry_id)
    return _official_item(f"/entry/{entry_id}/", result)


@app.get(
    "/api/fpl/managers/{entry_id}/history",
    response_model=OfficialFPLItemModel,
    tags=["Official FPL · Managers"],
    summary="Get a manager's official season history",
    operation_id="get_official_fpl_manager_history",
    dependencies=AUTHENTICATION_REQUIRED,
)
async def get_official_fpl_manager_history(entry_id: int = Path(..., ge=1)):
    result = await _official_call(scout.official_client.manager_history, entry_id)
    return _official_item(f"/entry/{entry_id}/history/", result)


@app.get(
    "/api/fpl/managers/{entry_id}/transfers",
    response_model=OfficialFPLCollectionModel,
    tags=["Official FPL · Managers"],
    summary="Get a manager's public official transfers",
    operation_id="get_official_fpl_manager_transfers",
    dependencies=AUTHENTICATION_REQUIRED,
)
async def get_official_fpl_manager_transfers(
    entry_id: int = Path(..., ge=1),
    gameweek: Optional[int] = Query(None, ge=1, le=38),
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=1000),
):
    results = await _official_call(
        scout.official_client.mapped_manager_transfers, entry_id
    )
    if gameweek is not None:
        results = [item for item in results if item.get("event") == gameweek]
    total = len(results)
    return _official_collection(
        f"/entry/{entry_id}/transfers/",
        results[offset : offset + limit],
        total=total,
    )


@app.get(
    "/api/fpl/managers/{entry_id}/gameweeks/{gameweek}/picks",
    response_model=OfficialFPLItemModel,
    tags=["Official FPL · Managers"],
    summary="Get a manager's official gameweek picks",
    operation_id="get_official_fpl_manager_picks",
    dependencies=AUTHENTICATION_REQUIRED,
)
async def get_official_fpl_manager_picks(
    entry_id: int = Path(..., ge=1),
    gameweek: int = Path(..., ge=1, le=38),
):
    result = await _official_call(
        scout.official_client.mapped_manager_picks, entry_id, gameweek
    )
    return _official_item(
        f"/entry/{entry_id}/event/{gameweek}/picks/", result
    )


@app.get(
    "/api/fpl/leagues/classic/{league_id}/standings",
    response_model=OfficialFPLItemModel,
    tags=["Official FPL · Leagues & Cups"],
    summary="Get paginated classic-league standings",
    operation_id="get_official_fpl_classic_league_standings",
    dependencies=AUTHENTICATION_REQUIRED,
)
async def get_official_fpl_classic_league_standings(
    league_id: int = Path(..., ge=1),
    page_standings: int = Query(1, ge=1),
    page_new_entries: int = Query(1, ge=1),
    phase: int = Query(1, ge=1),
):
    result = await _official_call(
        scout.official_client.classic_league_standings,
        league_id,
        page_standings,
        page_new_entries,
        phase,
    )
    endpoint = (
        f"/leagues-classic/{league_id}/standings/"
        f"?page_new_entries={page_new_entries}"
        f"&page_standings={page_standings}&phase={phase}"
    )
    return _official_item(endpoint, result)


@app.get(
    "/api/fpl/leagues/h2h/{league_id}/standings",
    response_model=OfficialFPLItemModel,
    tags=["Official FPL · Leagues & Cups"],
    summary="Get paginated head-to-head standings",
    operation_id="get_official_fpl_h2h_league_standings",
    dependencies=AUTHENTICATION_REQUIRED,
)
async def get_official_fpl_h2h_league_standings(
    league_id: int = Path(..., ge=1),
    page_standings: int = Query(1, ge=1),
    page_new_entries: int = Query(1, ge=1),
):
    result = await _official_call(
        scout.official_client.h2h_league_standings,
        league_id,
        page_standings,
        page_new_entries,
    )
    endpoint = (
        f"/leagues-h2h/{league_id}/standings/"
        f"?page_new_entries={page_new_entries}"
        f"&page_standings={page_standings}"
    )
    return _official_item(endpoint, result)


@app.get(
    "/api/fpl/leagues/h2h/{league_id}/matches",
    response_model=OfficialFPLItemModel,
    tags=["Official FPL · Leagues & Cups"],
    summary="Get paginated head-to-head matches",
    operation_id="get_official_fpl_h2h_league_matches",
    dependencies=AUTHENTICATION_REQUIRED,
)
async def get_official_fpl_h2h_league_matches(
    league_id: int = Path(..., ge=1),
    page: int = Query(1, ge=1),
    entry_id: Optional[int] = Query(None, ge=1),
    gameweek: Optional[int] = Query(None, ge=1, le=38),
):
    result = await _official_call(
        scout.official_client.h2h_league_matches,
        league_id,
        page,
        entry_id,
        gameweek,
    )
    return _official_item(
        f"/leagues-h2h-matches/league/{league_id}/", result
    )


@app.get(
    "/api/fpl/leagues/{league_id}/cup-status",
    response_model=OfficialFPLItemModel,
    tags=["Official FPL · Leagues & Cups"],
    summary="Get official league cup status",
    operation_id="get_official_fpl_league_cup_status",
    dependencies=AUTHENTICATION_REQUIRED,
)
async def get_official_fpl_league_cup_status(
    league_id: int = Path(..., ge=1),
):
    result = await _official_call(
        scout.official_client.league_cup_status, league_id
    )
    return _official_item(f"/league/{league_id}/cup-status/", result)


@app.get(
    "/api/fpl/regions",
    response_model=OfficialFPLCollectionModel,
    tags=["Official FPL · Reference & Rankings"],
    summary="List official FPL manager regions",
    operation_id="get_official_fpl_regions",
    dependencies=AUTHENTICATION_REQUIRED,
)
async def get_official_fpl_regions():
    results = await _official_call(scout.official_client.regions)
    return _official_collection("/regions/", results)


@app.get(
    "/api/fpl/set-piece-notes",
    response_model=OfficialFPLItemModel,
    tags=["Official FPL · Reference & Rankings"],
    summary="Get mapped official set-piece notes",
    operation_id="get_official_fpl_set_piece_notes",
    dependencies=AUTHENTICATION_REQUIRED,
)
async def get_official_fpl_set_piece_notes():
    result = await _official_call(scout.official_client.mapped_set_piece_notes)
    return _official_item("/team/set-piece-notes/", result)


@app.get(
    "/api/fpl/rankings/best-private-leagues",
    response_model=OfficialFPLCollectionModel,
    tags=["Official FPL · Reference & Rankings"],
    summary="Get official best private leagues",
    operation_id="get_official_fpl_best_private_leagues",
    dependencies=AUTHENTICATION_REQUIRED,
)
async def get_official_fpl_best_private_leagues():
    results = await _official_call(scout.official_client.best_private_leagues)
    return _official_collection("/stats/best-classic-private-leagues/", results)


@app.get(
    "/api/fpl/rankings/most-valuable-teams",
    response_model=OfficialFPLCollectionModel,
    tags=["Official FPL · Reference & Rankings"],
    summary="Get official most valuable teams",
    operation_id="get_official_fpl_most_valuable_teams",
    dependencies=AUTHENTICATION_REQUIRED,
)
async def get_official_fpl_most_valuable_teams():
    results = await _official_call(scout.official_client.most_valuable_teams)
    return _official_collection("/stats/most-valuable-teams/", results)


@app.get(
    "/api/fpl/gameweeks/{gameweek}/winners",
    response_model=OfficialFPLItemModel,
    tags=["Official FPL · Reference & Rankings"],
    summary="Get official gameweek winners",
    operation_id="get_official_fpl_event_winners",
    dependencies=AUTHENTICATION_REQUIRED,
)
async def get_official_fpl_event_winners(
    gameweek: int = Path(..., ge=1, le=38),
):
    result = await _official_call(scout.official_client.event_winners, gameweek)
    return _official_item(f"/winners/event/{gameweek}/", result)


@app.get(
    "/api/fpl/phases/{phase_id}/winners",
    response_model=OfficialFPLItemModel,
    tags=["Official FPL · Reference & Rankings"],
    summary="Get official phase winners",
    operation_id="get_official_fpl_phase_winners",
    dependencies=AUTHENTICATION_REQUIRED,
)
async def get_official_fpl_phase_winners(
    phase_id: int = Path(..., ge=1),
):
    result = await _official_call(scout.official_client.phase_winners, phase_id)
    return _official_item(f"/winners/phase/{phase_id}/", result)


# Current official details the web app shows for each squad player. They come
# with the squad, so a browser need not download all ~670 players for them.
SQUAD_OFFICIAL_FIELDS = (
    "team_id",
    "position",
    "price",
    "selected_by_percent",
    "status",
    "can_select",
    "news",
    "chance_of_playing_next_round",
    "total_points",
)


def _with_official_details(players: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Add each squad player's current official details to its prediction.

    Predicted values win where both have a field. The details come from the
    official client's cached bootstrap; if it cannot be read, the squad is
    returned as predicted rather than failing the request.
    """
    mapped_players = getattr(scout.official_client, "mapped_players", None)
    if not callable(mapped_players):
        return players
    try:
        official = {int(player["id"]): player for player in mapped_players()}
    except Exception as error:
        logger.warning("Serving the squad without official details: %s", error)
        return players
    detailed = []
    for player in players:
        details = official.get(int(player.get("id") or 0), {})
        detailed.append(
            {
                **{
                    field: details[field]
                    for field in SQUAD_OFFICIAL_FIELDS
                    if field in details
                },
                **player,
            }
        )
    return detailed


def _before_deadline(gameweek: int) -> bool:
    """Whether the gameweek's official deadline is known and still ahead.

    Transfers for a gameweek can be made only before its deadline. This is
    read from official FPL, not from the forecast's frozen flag: with the
    archive off, or a freeze that failed, a closed gameweek is not frozen.
    """
    bootstrap = getattr(scout.official_client, "bootstrap", None)
    if not callable(bootstrap):
        return False
    try:
        events = bootstrap().get("events", [])
    except Exception as error:
        logger.warning("Could not read the GW%d deadline: %s", gameweek, error)
        return False
    event = next(
        (item for item in events if int(item.get("id") or 0) == int(gameweek)), None
    )
    try:
        deadline = datetime.fromisoformat(
            str((event or {}).get("deadline_time")).replace("Z", "+00:00")
        )
    except ValueError:
        return False
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) < deadline


async def _generate_scout_response(
    gameweek: Optional[int], public=False
) -> ResponseModel:
    try:
        # The web page may get a stale forecast at once: it then asks for
        # /api/scout/refresh in a request of its own (refresh_due).
        predictions = await run_in_threadpool(
            scout.get_official_predictions,
            gameweek,
            collect_results=not public,
            allow_stale=public,
        )
        team = await run_in_threadpool(scout.select_optimal_team, predictions)
        await run_in_threadpool(scout.data_archive.capture_squad, predictions, team)
        prediction_gameweek = int(predictions.attrs["gameweek"])
        scout_team = await run_in_threadpool(
            _with_official_details, json.loads(team.to_json(orient="records"))
        )
        logger.info(
            "Generated %s scout team for gameweek %d",
            "public" if public else "authenticated",
            prediction_gameweek,
        )
        return ResponseModel(
            scout_team=scout_team,
            player_points=[]
            if public
            else json.loads(predictions.to_json(orient="records")),
            gameweek=prediction_gameweek,
            strategy=str(
                predictions.attrs.get("inference", {}).get(
                    "strategy", "model-ensemble"
                )
            ),
            # The version that made this forecast, which a frozen one keeps.
            version=str(predictions.attrs.get("app_version") or APP_VERSION),
            source=str(predictions.attrs.get("source", "official-fpl")),
            frozen=bool(predictions.attrs.get("frozen", False)),
            forecast_captured_at=predictions.attrs.get("forecast_captured_at"),
            freeze_method=predictions.attrs.get("freeze_method"),
            refresh_due=bool(predictions.attrs.get("refresh_due", False)),
        )
    except OfficialFPLAPIError as error:
        logger.exception("Official FPL data request failed")
        raise HTTPException(status_code=502, detail=str(error)) from error
    except (InferenceError, ValueError) as error:
        logger.exception("Scout inference failed")
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.get(
    "/api/scout",
    response_model=ResponseModel,
    tags=["Scout AI"],
    summary="Generate a public live AI scout squad",
    operation_id="generate_public_scout_team",
)
async def generate_public_scout_team(
    gameweek: Optional[int] = Query(None, ge=1, le=38),
):
    """Generate the web app's scout team from official and enriched history."""
    return await _generate_scout_response(gameweek, public=True)


@app.post(
    "/api/scout/sync-results",
    tags=["Scout AI"],
    summary="Collect official results after displaying a saved squad",
    operation_id="sync_public_scout_results",
)
async def sync_public_scout_results() -> dict[str, str]:
    """Keep archive work in an active request without delaying the squad.

    Collection retains its archive cooldown. A separate request keeps CPU
    available on request-billed Cloud Run without awaiting it in the web UI.
    """
    result = await run_in_threadpool(
        scout.data_archive.collect_results, scout.official_client
    )
    return {"status": str(result["status"])}


@app.post(
    "/api/scout/refresh",
    tags=["Scout AI"],
    summary="Predict a gameweek again after a stale squad was served",
    operation_id="refresh_public_scout_predictions",
)
async def refresh_public_scout_predictions(
    gameweek: Optional[int] = Query(None, ge=1, le=38),
) -> dict[str, str]:
    """Refresh a cached forecast inside a request of its own.

    A squad response with `refresh_due` was served from an older forecast
    so the page did not wait. The page then calls this, and the prediction
    runs while this request holds CPU, which request-billed Cloud Run only
    allocates during requests. It joins a prediction already under way.
    """
    try:
        status = await run_in_threadpool(scout.refresh_predictions, gameweek)
    except OfficialFPLAPIError as error:
        logger.exception("Official FPL data request failed during refresh")
        raise HTTPException(status_code=502, detail=str(error)) from error
    except (InferenceError, ValueError) as error:
        logger.exception("Scout refresh failed")
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"status": status}


@app.get(
    "/api/scout/team-rating",
    response_model=TeamRatingModel,
    tags=["Scout AI"],
    summary="Rate a published FPL manager squad with AI",
    operation_id="rate_public_manager_team",
)
async def rate_public_manager_team(
    entry_id: int = Query(..., ge=1, description="Public FPL manager team ID"),
    gameweek: int = Query(..., ge=1, le=38),
):
    """Score a manager's latest published picks for the selected Gameweek."""
    try:
        manager = await _official_call(scout.official_client.mapped_manager, entry_id)
        current_event_value = manager.get("current_event")
        current_event = (
            gameweek if current_event_value is None else int(current_event_value)
        )
        picks_gameweek = min(gameweek, current_event)
        if picks_gameweek < 1:
            raise HTTPException(
                status_code=422,
                detail="This manager does not have a published FPL squad yet.",
            )
        picks_payload = await _official_call(
            scout.official_client.mapped_manager_picks,
            entry_id,
            picks_gameweek,
        )
        predictions = await run_in_threadpool(
            scout.get_official_predictions, gameweek, collect_results=False
        )
        prediction_gameweek = int(predictions.attrs["gameweek"])

        prediction_records = json.loads(predictions.to_json(orient="records"))
        predictions_by_id = {
            int(player["id"]): player
            for player in prediction_records
            if player.get("id") is not None
        }
        picks = picks_payload.get("picks", [])
        if picks_gameweek < prediction_gameweek:
            # FPL's automatic substitutions do not carry over to a later
            # Gameweek. In the published one they stand, and it is scored so.
            picks = lineup_as_picked(
                picks,
                picks_payload.get("automatic_subs") or [],
                picks_payload.get("active_chip"),
            )
        squad = []
        for pick in picks:
            player_id = int(pick.get("element") or 0)
            official = pick.get("player") or {}
            prediction = predictions_by_id.get(player_id)
            if prediction is None:
                # Players FPL no longer lets managers select (for example, after
                # leaving the league) lack a projection, as do players added
                # after a closed gameweek's frozen forecast was captured. They
                # still count toward the published squad, with no points and no
                # availability, and are flagged ``projection_missing``.
                prediction = {
                    "expected_points": 0.0,
                    "availability_factor": 0.0,
                    "projection_missing": True,
                }
            role = (
                "captain"
                if pick.get("is_captain")
                else "vice" if pick.get("is_vice_captain") else ""
            )
            squad.append(
                {
                    **official,
                    **prediction,
                    "id": player_id,
                    "pick_position": int(pick.get("position") or 0),
                    "multiplier": int(pick.get("multiplier") or 0),
                    "is_captain": bool(pick.get("is_captain")),
                    "is_vice_captain": bool(pick.get("is_vice_captain")),
                    "role": role,
                }
            )
        benchmark = await run_in_threadpool(scout.select_optimal_team, predictions)
        benchmark_records = json.loads(benchmark.to_json(orient="records"))
        rating = rate_manager_team(squad, benchmark_records)
        frozen = bool(predictions.attrs.get("frozen", False))
        bank = manager.get("last_deadline_bank")
        transfers_open = not frozen and await run_in_threadpool(
            _before_deadline, prediction_gameweek
        )
        transfers = (
            []
            if not transfers_open
            else await run_in_threadpool(
                lambda: suggest_transfers(
                    squad,
                    _with_official_details(prediction_records),
                    None if bank is None else float(bank),
                )
            )
        )
        optimized_lineup = (
            optimize_lineup(squad, benchmark_records) if transfers_open else None
        )
        manager_name = " ".join(
            str(manager.get(field) or "").strip()
            for field in ("player_first_name", "player_last_name")
        ).strip()
        return TeamRatingModel(
            entry_id=entry_id,
            manager_name=manager_name or "FPL Manager",
            team_name=str(manager.get("name") or f"Team {entry_id}"),
            gameweek=prediction_gameweek,
            picks_gameweek=picks_gameweek,
            squad=sorted(squad, key=lambda player: player["pick_position"]),
            strategy=str(
                predictions.attrs.get("inference", {}).get(
                    "strategy", "model-ensemble"
                )
            ),
            # The version that made this forecast, which a frozen one keeps.
            version=str(predictions.attrs.get("app_version") or APP_VERSION),
            source=str(predictions.attrs.get("source", "official-fpl")),
            frozen=frozen,
            bank=bank,
            transfers_open=transfers_open,
            transfers=transfers,
            optimized_lineup=optimized_lineup,
            clubs_over_limit=clubs_over_limit(squad),
            active_chip=picks_payload.get("active_chip") or None,
            transfer_cost=int(
                (picks_payload.get("entry_history") or {}).get(
                    "event_transfers_cost"
                )
                or 0
            ),
            **rating,
        )
    except HTTPException as error:
        if error.status_code == 404:
            raise HTTPException(
                status_code=404,
                detail=(
                    "Manager or published picks not found. Check the team ID; "
                    "the current squad becomes public after the FPL deadline."
                ),
            ) from error
        raise
    except OfficialFPLAPIError as error:
        logger.exception("Official FPL team rating request failed")
        raise HTTPException(status_code=502, detail=str(error)) from error
    except (InferenceError, ValueError) as error:
        logger.exception("Manager team rating failed")
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.post(
    "/api/scout",
    response_model=ResponseModel,
    tags=["Scout AI"],
    summary="Generate an authenticated live AI scout squad",
    operation_id="generate_authenticated_scout_team",
)
async def generate_authenticated_scout_team(
    gameweek: Optional[int] = Query(None, ge=1, le=38),
    api_key: str = Depends(verify_api_key),
):
    """Generate a scout team without accepting user file uploads."""
    return await _generate_scout_response(gameweek, public=False)


@app.get(
    "/api/gw/scout",
    response_model=ResponseModel,
    tags=["Scout AI"],
    summary="Generate an authenticated AI gameweek squad",
    operation_id="get_gameweek_scout_team",
)
async def get_scout_team(
    gameweek: int = Query(..., ge=1, le=38),
    api_key: str = Depends(verify_api_key),
):
    """Generate a gameweek squad with official FPL as the primary source."""
    response = await _generate_scout_response(gameweek, public=False)
    response.player_points = []
    return response


@app.get(
    "/api/gw/playerpoints",
    response_model=ResponseModel,
    tags=["Scout AI"],
    summary="Generate and filter AI Scout Team predictions",
    operation_id="get_gameweek_player_predictions",
)
async def get_player_predictions(
    params: PlayerPointsModel = Depends(),
    api_key: str = Depends(verify_api_key),
):
    """Generate enriched projections and apply optional player filters."""
    response = await _generate_scout_response(params.gameweek, public=False)
    filters = params.model_dump(exclude_unset=True)
    filters.pop("gameweek", None)

    def matches(player):
        for key, value in filters.items():
            if value is None:
                continue
            candidate = player.get(key)
            if key in {"web_name", "team_name"}:
                if str(candidate or "").casefold() != str(value).casefold():
                    return False
            elif key == "was_home":
                # Blank and mixed-venue double gameweeks have no single venue.
                if candidate is None or bool(candidate) != value:
                    return False
            elif candidate != value:
                return False
        return True

    response.scout_team = []
    response.player_points = [
        player for player in response.player_points if matches(player)
    ]
    return response


# Hidden from the public schema and /api catalog; every route needs a token.
app.include_router(admin_api.router, include_in_schema=False)
admin_api.bind(
    lambda: globals().get("scout"),
    config=config,
    metrics=request_metrics,
    log_buffer=log_buffer,
    is_production=IS_PRODUCTION,
)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
