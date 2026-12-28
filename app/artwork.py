"""Cover preparation, its cache and the optional publication over MQTT."""

import asyncio
import json
import time
from io import BytesIO
from typing import Any

from PIL import Image
from fastapi import HTTPException
from fastapi.responses import Response

from . import runtime
from .art import ArtOptions, art_version, bytes_hash, display_ready_rgb565, image_to_rgb565
from .image_fetch import ImageNotAllowed, ImageUnavailable
from .models import PlaybackSnapshot
from .spotify import SpotifyClient


mqtt_art_publish_task: asyncio.Task[None] | None = None
mqtt_art_publish_key: str | None = None
MQTT_ART_TOPIC_KEYS = ("art/current/rgb565", "art/next/rgb565", "art/previous/rgb565")
mqtt_art_cleared = False
# The older firmware loads these covers. Others never do, so they are made ahead only for somebody who asked lately.
RGB565_WANTED_SECONDS = 24 * 3600.0
rgb565_asked_at: float | None = None


def note_rgb565_asked() -> None:
    global rgb565_asked_at
    rgb565_asked_at = time.monotonic()


def makes_rgb565_ahead() -> bool:
    asked_lately = rgb565_asked_at is not None and time.monotonic() - rgb565_asked_at < RGB565_WANTED_SECONDS
    return runtime.settings.mqtt_art_enabled or asked_lately


async def clear_unused_mqtt_art() -> None:
    """Remove covers that an older bridge, or an earlier setting, left retained on the broker."""
    global mqtt_art_cleared
    if runtime.settings.mqtt_art_enabled or mqtt_art_cleared:
        return
    mqtt_art_cleared = True
    for topic_key in MQTT_ART_TOPIC_KEYS:
        runtime.broker.publish_mqtt_text(runtime.broker.mqtt_topic(topic_key), "", retain=True)


def mqtt_art_options() -> ArtOptions:
    return ArtOptions(
        size=runtime.settings.mqtt_knob_art_size,
        swap=runtime.settings.mqtt_knob_art_swap,
        variant=runtime.settings.mqtt_knob_art_variant,
    )


async def prewarm_cached_track_art(client: SpotifyClient, state: PlaybackSnapshot | None, art_options: ArtOptions) -> None:
    if state is None:
        return
    for cached_track in (state.next_track, state.previous_track):
        if isinstance(cached_track, dict):
            await prewarm_track_art(client, cached_track, art_options)


async def prewarm_track_art(client: SpotifyClient, track: dict[str, Any], art_options: ArtOptions) -> None:
    image_id = track.get("album_art_id")
    image_url = track.get("album_art_url")
    if not isinstance(image_id, str) or not image_id:
        return
    if not isinstance(image_url, str) or not image_url:
        return
    try:
        await cached_rgb565_art(client, image_id, image_url, art_options)
    except Exception as exc:
        runtime.broker.mark_spotify_error(exc)


async def publish_mqtt_art(topic_key: str, payload: bytes) -> None:
    if runtime.settings.mqtt_art_enabled:
        await runtime.broker.publish_mqtt_retained_bytes(topic_key, payload)


async def publish_mqtt_art_payloads(client: SpotifyClient, state: PlaybackSnapshot | None, art_options: ArtOptions) -> None:
    """Prepare the covers for the HTTP endpoints and, when enabled, publish them over MQTT too."""
    if state is None:
        return
    current_image_id = state.album_art_id or state.knob_art_version
    if current_image_id and state.album_art_url:
        try:
            payload = await cached_rgb565_art(client, current_image_id, state.album_art_url, art_options)
            await publish_mqtt_art("art/current/rgb565", payload)
        except Exception as exc:
            runtime.broker.mark_spotify_error(exc)

    for topic_key, track in (
        ("art/next/rgb565", state.next_track),
        ("art/previous/rgb565", state.previous_track),
    ):
        if not isinstance(track, dict):
            continue
        image_id = track.get("album_art_id")
        image_url = track.get("album_art_url")
        if not isinstance(image_id, str) or not image_id:
            continue
        if not isinstance(image_url, str) or not image_url:
            continue
        try:
            payload = await cached_rgb565_art(client, image_id, image_url, art_options)
            await publish_mqtt_art(topic_key, payload)
        except Exception as exc:
            runtime.broker.mark_spotify_error(exc)


def mqtt_art_state_key(state: PlaybackSnapshot | None, art_options: ArtOptions) -> str:
    if state is None:
        return "none"
    adjacent_ids = []
    for track in (state.next_track, state.previous_track):
        adjacent_ids.append(track.get("album_art_id") if isinstance(track, dict) else None)
    return json.dumps(
        [state.album_art_id or state.knob_art_version, *adjacent_ids, art_options.size, art_options.variant, art_options.swap],
        separators=(",", ":"),
    )


def schedule_mqtt_art_publish(client: SpotifyClient, state: PlaybackSnapshot | None, art_options: ArtOptions) -> None:
    global mqtt_art_publish_key, mqtt_art_publish_task
    if not makes_rgb565_ahead():
        return
    key = mqtt_art_state_key(state, art_options)
    if key == mqtt_art_publish_key:
        return
    mqtt_art_publish_key = key
    if mqtt_art_publish_task is not None and not mqtt_art_publish_task.done():
        mqtt_art_publish_task.cancel()
    mqtt_art_publish_task = asyncio.create_task(publish_mqtt_art_payloads(client, state, art_options))


def annotate_mqtt_art(snapshot: dict[str, Any], state: PlaybackSnapshot | None, art_options: ArtOptions) -> None:
    if state is None:
        return

    current_image_id = state.album_art_id or state.knob_art_version
    if current_image_id and isinstance(snapshot.get("art"), dict):
        add_mqtt_art_fields(snapshot["art"], current_image_id, art_options, "art/current/rgb565")

    for key, topic_key in (
        ("next_track", "art/next/rgb565"),
        ("previous_track", "art/previous/rgb565"),
    ):
        track = snapshot.get(key)
        if not isinstance(track, dict):
            continue
        art = track.get("art")
        image_id = track.get("album_art_id")
        if isinstance(art, dict) and isinstance(image_id, str) and image_id:
            add_mqtt_art_fields(art, image_id, art_options, topic_key)


def add_mqtt_art_fields(art: dict[str, Any], image_id: str, art_options: ArtOptions, topic_key: str) -> None:
    if runtime.settings.mqtt_art_enabled:
        art["mqtt_topic"] = runtime.broker.mqtt_topic(topic_key)
    art["local_cache_path"] = str(runtime.art_cache.path_for(image_id, art_options))


async def fetch_cover(client: SpotifyClient, url: str) -> bytes:
    try:
        return await client.fetch_image(url)
    except ImageNotAllowed as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ImageUnavailable as exc:
        raise HTTPException(status_code=404 if exc.status_code == 404 else 502, detail=str(exc)) from exc


async def cached_rgb565_art(
    client: SpotifyClient,
    image_id: str,
    url: str,
    options: ArtOptions,
) -> bytes:
    cached = await asyncio.to_thread(runtime.art_cache.get, image_id, options)
    if cached is not None:
        return cached
    raw = await fetch_cover(client, url)

    def make() -> bytes:
        payload = display_ready_rgb565(raw, options)
        runtime.art_cache.set(image_id, options, payload)
        return payload

    return await asyncio.to_thread(make)


def rgb565_response(payload: bytes, options: ArtOptions, image_id: str) -> Response:
    return Response(
        content=payload,
        media_type="application/octet-stream",
        headers={
            "X-Image-Width": str(options.size),
            "X-Image-Height": str(options.size),
            "X-Image-Format": "rgb565",
            "X-Image-Byte-Order": options.byte_order,
            "X-Image-Target": "rotary-os-lvgl-image-source" if options.byte_order == "rotary-lvgl" else "generic-rgb565",
            "X-Image-Variant": options.variant,
            "X-Image-Version": art_version(image_id, options),
            "X-Image-Hash": bytes_hash(payload),
            "Cache-Control": "public, max-age=86400",
        },
    )


async def resized_image_response(
    client: SpotifyClient,
    url: str,
    size: int,
    output_format: str,
) -> Response:
    image_bytes = await resized_image_bytes(client, url, size, output_format)
    return Response(content=image_bytes, media_type="image/jpeg")


async def resized_image_bytes(
    client: SpotifyClient,
    url: str,
    size: int,
    output_format: str,
) -> bytes:
    raw = await fetch_cover(client, url)
    return await asyncio.to_thread(resize, raw, size, output_format)


def resize(raw: bytes, size: int, output_format: str) -> bytes:
    with Image.open(BytesIO(raw)) as image:
        image = image.convert("RGB")
        image.thumbnail((size, size), Image.Resampling.LANCZOS)
        canvas = Image.new("RGB", (size, size), (0, 0, 0))
        x = (size - image.width) // 2
        y = (size - image.height) // 2
        canvas.paste(image, (x, y))

        if output_format == "RGB565":
            return image_to_rgb565(canvas)

        output = BytesIO()
        canvas.save(output, format="JPEG", quality=85, optimize=True)
        return output.getvalue()
