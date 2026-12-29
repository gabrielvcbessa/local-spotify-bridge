"""Playback state, target speaker, controls and the WebSocket."""

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect

from . import artwork, device_targets, knob_state, runtime
from .art import ArtOptions, bytes_hash
from .broker import ConnectionBroker
from .knob import knob_snapshot
from .models import PlaybackCommand, SeekCommand, TargetDeviceCommand, TransferPlaybackCommand, VolumeCommand
from .open_reads import limited, may_ask_spotify
from .security import require_api_key
from .spotify import SpotifyClient, SpotifyNotConfigured
from .store import RuntimeStore, TargetDevice


router = APIRouter()


@router.get("/v1/state")
async def get_state(
    request: Request,
    refresh: bool = False,
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
    state_broker: Annotated[ConnectionBroker, Depends(runtime.bridge_broker)] = runtime.broker,
) -> dict[str, Any]:
    refresh = refresh and await may_ask_spotify(request)
    if refresh:
        try:
            await state_broker.look(client.current_playback, wait=True)
        except Exception as exc:
            raise runtime.translate_spotify_error(exc) from exc
    return {
        "version": state_broker.version,
        "state": runtime.state_payload(state_broker.current_state, request) if state_broker.current_state else None,
    }


@router.get("/v1/target")
async def get_target(
    may_ask: Annotated[bool, Depends(may_ask_spotify)],
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
    state_store: Annotated[RuntimeStore, Depends(runtime.runtime_store)] = runtime.store,
) -> dict[str, Any]:
    target = state_store.get_target_device()
    resolved_device_id = None
    readiness = None
    if target and client.spotify_configured:
        try:
            readiness = await device_targets.target_device_readiness(client, target, refresh=may_ask)
            resolved_device_id = device_targets.explicit_device_id(readiness.get("resolved_device_id"))
        except Exception as exc:
            runtime.broker.mark_spotify_error(exc)
    return {
        "target": target.model_dump(mode="json") if target else None,
        "resolved_device_id": resolved_device_id,
        "readiness": readiness,
    }


@router.get("/v1/target/verify", dependencies=[Depends(limited)])
async def verify_target_for_live_control(
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
    state_store: Annotated[RuntimeStore, Depends(runtime.runtime_store)] = runtime.store,
) -> dict[str, Any]:
    target = state_store.get_target_device()
    if target is None:
        readiness = device_targets.target_device_readiness_from_devices(None, None, checked_at=datetime.now(UTC).isoformat())
        raise HTTPException(
            status_code=409,
            detail={"message": "No target device is configured for live control.", "readiness": readiness},
        )
    if not client.spotify_configured:
        readiness = device_targets.target_device_readiness_from_devices(target, None, checked_at=datetime.now(UTC).isoformat())
        raise HTTPException(
            status_code=409,
            detail={"message": "Spotify credentials are required to verify a live target.", "readiness": readiness},
        )

    try:
        readiness = await device_targets.target_device_readiness(client, target, refresh=True)
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc
    if not readiness.get("ready_for_live_control", False):
        raise HTTPException(
            status_code=409,
            detail={"message": "Target device is not ready for live control.", "readiness": readiness},
        )
    return {
        "ok": True,
        "target": target.model_dump(mode="json"),
        "resolved_device_id": device_targets.explicit_device_id(readiness.get("resolved_device_id")),
        "readiness": readiness,
    }


@router.get("/v1/knob/snapshot")
async def get_knob_snapshot(
    request: Request,
    refresh: bool = False,
    art_size: int = Query(default=360, ge=32, le=640),
    art_format: str = Query(default="rotary-lvgl", pattern="^(rotary-lvgl|rgb565)$"),
    swap: str = Query(default="lvgl", pattern="^(lvgl|none)$"),
    art_variant: str = Query(default="player-bg", pattern="^player-bg$"),
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
    state_broker: Annotated[ConnectionBroker, Depends(runtime.bridge_broker)] = runtime.broker,
) -> dict[str, Any]:
    if art_format == "rotary-lvgl":
        swap = "lvgl"
    refresh = refresh and await may_ask_spotify(request)
    if refresh:
        try:
            await state_broker.look(client.current_playback, wait=True)
        except Exception as exc:
            raise runtime.translate_spotify_error(exc) from exc
    art_options = ArtOptions(size=art_size, swap=swap, variant=art_variant)
    context_name = await knob_state.resolved_context_name(
        client,
        state_broker.current_state,
        resolve_inline=refresh,
    )
    art_hash = None
    if state_broker.current_state and state_broker.current_state.album_art_url:
        image_id = state_broker.current_state.album_art_id or state_broker.current_state.knob_art_version
        if image_id:
            try:
                art_payload = await artwork.cached_rgb565_art(
                    client,
                    image_id,
                    state_broker.current_state.album_art_url,
                    art_options,
                )
                art_hash = bytes_hash(art_payload)
            except Exception as exc:
                raise runtime.translate_spotify_error(exc) from exc

    await artwork.prewarm_cached_track_art(client, state_broker.current_state, art_options)
    return knob_snapshot(
        version=state_broker.version,
        state=state_broker.current_state,
        base_url=runtime.public_base_url(request),
        spotify_configured=client.spotify_configured,
        art_options=art_options,
        art_hash=art_hash,
        context_name=context_name,
        saved_of=state_broker.hearts.of,
    )


@router.post("/v1/target", dependencies=[Depends(require_api_key), Depends(runtime.running_command)])
async def set_target(
    command: TargetDeviceCommand,
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
    state_store: Annotated[RuntimeStore, Depends(runtime.runtime_store)] = runtime.store,
) -> dict[str, Any]:
    if not command.device_id and not command.device_name:
        state_store.set_target_device(None)
        await knob_state.publish_mqtt_status(command_type="clear_target", command_ok=True, force_publish=True)
        return {"target": None, "resolved_device_id": None}

    target = TargetDevice(device_id=command.device_id, device_name=command.device_name)
    resolved_device_id = command.device_id
    readiness: dict[str, Any] | None = None
    transfer_succeeded = False
    try:
        if client.spotify_configured:
            readiness = await device_targets.target_device_readiness(client, target, refresh=True)
            resolved_device_id = device_targets.explicit_device_id(readiness.get("resolved_device_id"))
        if command.transfer_playback and not client.spotify_configured:
            raise SpotifyNotConfigured(
                "Spotify credentials are required to transfer playback while setting target."
            )
        if command.transfer_playback and not (readiness or {}).get("safe_for_live_control", False):
            raise HTTPException(status_code=409, detail={"message": "Target device is not safe for live control.", "readiness": readiness})
        if command.transfer_playback and resolved_device_id:
            await client.transfer_playback(resolved_device_id, command.play)
            transfer_succeeded = True
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc

    state_store.set_target_device(target)
    try:
        if transfer_succeeded:
            await knob_state.publish_mqtt_status(command_type="transfer", command_ok=True)
            published_state = await knob_state.refresh_after_successful_command(
                client,
                follow_up_delays=runtime.settings.command_followup_refresh_delays_for("transfer"),
            )
            device_refresh_ok = await knob_state.refresh_devices_after_successful_command(client)
            await knob_state.publish_mqtt_status(
                command_type="transfer",
                command_ok=True,
                command_metadata={
                    "state_version": runtime.broker.version,
                    "published_state": published_state,
                    "state_refresh_ok": published_state,
                    "state_publish_forced": True,
                    "playback_affecting": True,
                    "expected_playing": command.play,
                    "queue_status_published": published_state,
                    "queue_status_source": "retained_state_adjacent_tracks",
                    "device_refresh_ok": device_refresh_ok,
                    "published_devices": device_refresh_ok,
                },
            )
        else:
            device_refresh_ok = None
            if client.spotify_configured:
                await knob_state.refresh_devices_and_publish(client)
                device_refresh_ok = True
            command_metadata = (
                {
                    "device_refresh_ok": device_refresh_ok,
                    "published_devices": device_refresh_ok,
                }
                if device_refresh_ok is not None
                else None
            )
            await knob_state.publish_mqtt_status(
                command_type="set_target",
                command_ok=True,
                command_metadata=command_metadata,
                force_publish=True,
            )
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc
    return {
        "target": target.model_dump(mode="json"),
        "resolved_device_id": resolved_device_id,
        "readiness": readiness,
    }


@router.websocket("/v1/ws")
async def websocket_state(websocket: WebSocket) -> None:
    await runtime.broker.add_websocket(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        await runtime.broker.remove_websocket(websocket)


@router.post("/v1/control/play", status_code=204, dependencies=[Depends(require_api_key), Depends(runtime.running_command)])
async def play(command: PlaybackCommand, client: Annotated[SpotifyClient, Depends(runtime.spotify_client)]):
    body = command.model_dump(exclude_none=True, exclude={"device_id"})
    try:
        await device_targets.rest_send_to_player(
            client, "play", command.device_id, lambda speaker: client.play(body=body, device_id=speaker)
        )
        await knob_state.publish_mqtt_status(command_type="play", command_ok=True)
        await knob_state.publish_rest_command_refresh_status(
            client,
            "play",
            follow_up_delays=runtime.settings.command_followup_refresh_delays_for("play"),
            expected_playing=True,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc


@router.post("/v1/control/pause", status_code=204, dependencies=[Depends(require_api_key), Depends(runtime.running_command)])
async def pause(
    device_id: str | None = None,
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
):
    try:
        await device_targets.rest_send_to_player(client, "pause", device_id, lambda speaker: client.pause(device_id=speaker))
        await knob_state.publish_mqtt_status(command_type="pause", command_ok=True)
        await knob_state.publish_rest_command_refresh_status(
            client,
            "pause",
            follow_up_delays=runtime.settings.command_followup_refresh_delays_for("pause"),
            expected_playing=False,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc


@router.post("/v1/control/next", status_code=204, dependencies=[Depends(require_api_key), Depends(runtime.running_command)])
async def next_track(
    device_id: str | None = None,
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
):
    try:
        await device_targets.rest_send_to_player(client, "next", device_id, lambda speaker: client.next_track(device_id=speaker))
        runtime.broker.mark_forward_transition_expected()
        await knob_state.publish_mqtt_status(command_type="next", command_ok=True)
        await knob_state.publish_rest_command_refresh_status(
            client,
            "next",
            follow_up_delays=runtime.settings.command_followup_refresh_delays_for("next"),
            expected_playing=True,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc


@router.post("/v1/control/previous", status_code=204, dependencies=[Depends(require_api_key), Depends(runtime.running_command)])
async def previous_track(
    device_id: str | None = None,
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
):
    try:
        await device_targets.rest_send_to_player(
            client, "previous", device_id, lambda speaker: client.previous_track(device_id=speaker)
        )
        runtime.broker.mark_back_transition_expected()
        await knob_state.publish_mqtt_status(command_type="previous", command_ok=True)
        await knob_state.publish_rest_command_refresh_status(
            client,
            "previous",
            follow_up_delays=runtime.settings.command_followup_refresh_delays_for("previous"),
            expected_playing=True,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc


@router.post("/v1/control/transfer", status_code=204, dependencies=[Depends(require_api_key), Depends(runtime.running_command)])
async def transfer_playback(
    command: TransferPlaybackCommand,
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
):
    try:
        readiness = await device_targets.target_device_readiness(client, TargetDevice(device_id=command.device_id), refresh=True)
        if not readiness.get("safe_for_live_control", False):
            raise HTTPException(status_code=409, detail={"message": "Target device is not safe for live control.", "readiness": readiness})
        await client.transfer_playback(command.device_id, command.play)
        runtime.store.set_target_device(TargetDevice(device_id=command.device_id))
        await knob_state.publish_mqtt_status(command_type="transfer", command_ok=True)
        published_state = await knob_state.refresh_after_successful_command(client, follow_up_delays=runtime.settings.command_followup_refresh_delays_for("transfer"))
        device_refresh_ok = await knob_state.refresh_devices_after_successful_command(client)
        await knob_state.publish_mqtt_status(
            command_type="transfer",
            command_ok=True,
            command_metadata={
                "state_version": runtime.broker.version,
                "published_state": published_state,
                "state_refresh_ok": published_state,
                "state_publish_forced": True,
                "playback_affecting": True,
                "expected_playing": command.play,
                "queue_status_published": published_state,
                "queue_status_source": "retained_state_adjacent_tracks",
                "device_refresh_ok": device_refresh_ok,
                "published_devices": device_refresh_ok,
            },
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc


@router.post("/v1/control/seek", status_code=204, dependencies=[Depends(require_api_key), Depends(runtime.running_command)])
async def seek(command: SeekCommand, client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify):
    try:
        await device_targets.rest_send_to_player(
            client, "seek", command.device_id, lambda speaker: client.seek(command.position_ms, speaker)
        )
        await knob_state.publish_mqtt_status(command_type="seek", command_ok=True)
        await knob_state.publish_rest_command_refresh_status(client, "seek")
    except HTTPException:
        raise
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc


@router.post("/v1/control/volume", status_code=204, dependencies=[Depends(require_api_key), Depends(runtime.running_command)])
async def set_volume(
    command: VolumeCommand,
    client: Annotated[SpotifyClient, Depends(runtime.spotify_client)] = runtime.spotify,
):
    try:
        await device_targets.rest_send_to_player(
            client, "volume_set", command.device_id, lambda speaker: client.set_volume(command.volume_percent, speaker)
        )
        await knob_state.publish_mqtt_status(command_type="volume_set", command_ok=True)
        await knob_state.publish_rest_command_refresh_status(client, "volume_set")
    except Exception as exc:
        raise runtime.translate_spotify_error(exc) from exc
