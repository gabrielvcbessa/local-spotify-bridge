"""Device, playlist and knob endpoints."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from . import command_flow, device_targets, knob_state, library_payloads, runtime
from .library_payloads import as_played
from .open_reads import limited, may_ask_spotify
from .security import require_api_key
from .spotify import SpotifyClient, compact_playlists, compact_recent_tracks, compact_tracks


router = APIRouter()


@router.get("/v1/devices")
async def devices(
    may_ask: Annotated[bool, Depends(may_ask_spotify)],
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
):
    try:
        device_list = await device_targets.current_devices(client, refresh=may_ask)
        return {"devices": device_list}
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc


@router.get("/v1/playlists", dependencies=[Depends(limited)])
async def playlists(
    limit: int = Query(default=50, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
):
    try:
        return await client.playlists(limit=limit, offset=offset)
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc


@router.get("/v1/library/playlists", dependencies=[Depends(limited)])
async def compact_library_playlists(
    limit: int = Query(default=50, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
):
    try:
        return compact_playlists(await client.playlists(limit=limit, offset=offset)).model_dump(mode="json")
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc


@router.get("/v1/playlists/{playlist_id}/tracks", dependencies=[Depends(limited)])
async def playlist_tracks(
    playlist_id: str,
    limit: int = Query(default=100, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
):
    try:
        return await client.playlist_tracks(playlist_id, limit=limit, offset=offset)
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc


@router.get("/v1/library/playlists/{playlist_id}/tracks", dependencies=[Depends(limited)])
async def compact_playlist_tracks(
    playlist_id: str,
    limit: int = Query(default=100, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
):
    try:
        payload = await client.playlist_tracks(playlist_id, limit=limit, offset=offset)
        return as_played(compact_tracks(payload)).model_dump(mode="json")
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc


@router.get("/v1/saved-tracks", dependencies=[Depends(limited)])
async def saved_tracks(
    limit: int = Query(default=50, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
):
    try:
        return await client.saved_tracks(limit=limit, offset=offset)
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc


@router.get("/v1/library/saved-tracks", dependencies=[Depends(limited)])
async def compact_saved_tracks(
    limit: int = Query(default=50, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
):
    try:
        return as_played(compact_tracks(await client.saved_tracks(limit=limit, offset=offset))).model_dump(mode="json")
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc


@router.get("/v1/recent-tracks", dependencies=[Depends(limited)])
async def recent_tracks(
    limit: int = Query(default=50, ge=1, le=50),
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
):
    try:
        return await client.recently_played_tracks(limit=limit)
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc


@router.get("/v1/library/recent-tracks", dependencies=[Depends(limited)])
async def compact_recent_library_tracks(
    limit: int = Query(default=50, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
):
    try:
        page = compact_recent_tracks(await client.recently_played_tracks(limit=50), limit=limit, offset=offset)
        return as_played(page).model_dump(mode="json")
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc


@router.get("/v1/knob/status")
async def knob_status() -> dict[str, Any]:
    return knob_state.mqtt_status_payload()


@router.get("/v1/knob/library/root")
async def knob_library_root(
    request: Request,
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
) -> dict[str, Any]:
    try:
        if library_payloads.read_playlists.totals is None:
            await limited(request)
        return await library_payloads.build_library_root_payload(client)
    except HTTPException:
        raise
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc


@router.get("/v1/knob/library/playlists")
async def knob_library_playlists(
    request: Request,
    request_id: str | None = None,
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
) -> dict[str, Any]:
    try:
        if library_payloads.read_playlists.read_at is None:
            await limited(request)
        return await library_payloads.build_full_playlists_payload(client, request_id=request_id)
    except HTTPException:
        raise
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc


@router.get("/v1/knob/library/page", dependencies=[Depends(limited)])
async def knob_library_page(
    kind: str = Query(pattern="^(playlists|saved_tracks|recent_tracks|playlist_tracks|devices)$"),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=3, ge=1, le=10),
    page: int = Query(default=0, ge=0, le=3),
    parent_uri: str | None = None,
    request_id: str | None = None,
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
) -> dict[str, Any]:
    try:
        return await library_payloads.build_library_page_payload(
            client,
            request_id=request_id,
            page=page,
            kind=kind,
            offset=offset,
            limit=limit,
            parent_uri=parent_uri,
        )
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc


@router.get("/v1/knob/devices")
async def knob_devices(
    may_ask: Annotated[bool, Depends(may_ask_spotify)],
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=3, ge=1, le=10),
    request_id: str | None = None,
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
) -> dict[str, Any]:
    try:
        return await device_targets.build_devices_payload(client, request_id=request_id, offset=offset, limit=limit, refresh=may_ask)
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc


@router.post("/v1/knob/request", dependencies=[Depends(require_api_key)])
async def knob_request(command: dict[str, Any]) -> dict[str, Any]:
    try:
        return await command_flow.handle_mqtt_request(command)
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc


@router.post("/v1/knob/command", dependencies=[Depends(require_api_key), Depends(runtime.running_command)])
async def knob_command(command: dict[str, Any]) -> dict[str, Any]:
    try:
        return await command_flow.handle_mqtt_command(command)
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc


@router.get("/v1/knob/config")
async def get_knob_config() -> dict[str, Any]:
    return knob_state.mqtt_knob_config()
