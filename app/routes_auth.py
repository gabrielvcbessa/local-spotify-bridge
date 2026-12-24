"""Spotify login endpoints."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import background, knob_state, runtime
from .security import is_authorized, login_page, oauth_states, require_api_key, require_oauth_state
from .spotify import SpotifyClient


router = APIRouter()


def wants_browser_redirect(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    return "text/html" in accept and "application/json" not in accept


@router.get("/v1/auth/login", response_model=None)
async def auth_login(
    request: Request,
    state: str | None = None,
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
) -> Any:
    # Whoever finishes a login replaces the stored Spotify account, so starting one needs the key.
    if not is_authorized(request) and wants_browser_redirect(request):
        return login_page(destination="spotify")
    await require_api_key(request)
    try:
        # A state chosen by the caller is passed on for its own callback, but only a state issued here
        # is accepted by the callback of this bridge. Otherwise another site could choose one.
        authorize_url = client.authorize_url(state or oauth_states.issue())
        if wants_browser_redirect(request):
            return RedirectResponse(authorize_url, status_code=302)
        return {
            "authorize_url": authorize_url,
            "redirect_uri": runtime.settings.spotify_redirect_uri,
            "scopes": runtime.settings.spotify_scope_list,
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc


@router.get("/v1/auth/callback", dependencies=[Depends(require_oauth_state)])
async def auth_callback(
    code: str | None = None,
    error: str | None = None,
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
) -> dict[str, Any]:
    if error:
        raise HTTPException(status_code=400, detail={"spotify_error": error})
    if not code:
        raise HTTPException(status_code=400, detail="Missing Spotify authorization code.")

    try:
        token = await client.exchange_code(code)
        if token.get("refresh_token"):
            background.poller.start()
    except HTTPException:
        raise
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc

    return {
        "message": "Spotify runtime credential saved. The bridge is configured now; no restart is required.",
        "refresh_token_saved": bool(token.get("refresh_token")),
        "spotify_refresh_token_source": client.refresh_token_source,
        "access_token_expires_in": token.get("expires_in"),
        "scope": token.get("scope"),
        "token_type": token.get("token_type"),
    }


@router.delete("/v1/auth/token", dependencies=[Depends(require_api_key)])
async def auth_disconnect(
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
) -> dict[str, Any]:
    env_refresh_token_configured = client.disconnect_runtime_credentials()
    runtime.broker.current_state = None
    await knob_state.publish_mqtt_status(command_type="disconnect_spotify", command_ok=not env_refresh_token_configured)
    message = (
        "Persisted Spotify token cleared, but SPOTIFY_REFRESH_TOKEN is still configured in the environment."
        if env_refresh_token_configured
        else "Spotify disconnected. Pair again from /v1/auth/login."
    )
    return {
        "message": message,
        "persisted_refresh_token_cleared": True,
        "env_refresh_token_configured": env_refresh_token_configured,
        "spotify_refresh_token_source": client.refresh_token_source,
        "spotify_configured": client.spotify_configured,
    }
