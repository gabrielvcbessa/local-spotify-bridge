"""FastAPI application: puts the routers, error handlers and background work together."""

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from . import (
    background,
    routes_art,
    routes_auth,
    routes_firmware,
    routes_library,
    routes_pictures,
    routes_playback,
    routes_system,
)
from .journal import HttpToJournal
from .spotify import SpotifyAuthNotConfigured, SpotifyNotConfigured


app = FastAPI(
    title="Local Spotify Bridge",
    description="REST, WebSocket, and MQTT bridge for local Spotify controls and playback state.",
    version="0.1.0",
    lifespan=background.lifespan,
)
app.add_middleware(HttpToJournal)
# The order matters: the first matching route answers.
for routes in (
    routes_system,
    routes_auth,
    routes_playback,
    routes_library,
    routes_firmware,
    routes_pictures,
    routes_art,
):
    app.include_router(routes.router)


@app.exception_handler(SpotifyNotConfigured)
async def spotify_not_configured_handler(_, exc: SpotifyNotConfigured):
    return JSONResponse(status_code=503, content={"detail": str(exc)})


@app.exception_handler(SpotifyAuthNotConfigured)
async def spotify_auth_not_configured_handler(_, exc: SpotifyAuthNotConfigured):
    return JSONResponse(status_code=503, content={"detail": str(exc)})
