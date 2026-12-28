import hashlib
import json
import time
from collections.abc import Callable
from typing import Any

from .art import ArtOptions, art_version
from .context_cache import playback_context_parts
from .models import PlaybackSnapshot
from .tidy_names import shown_names


def knob_context(state: PlaybackSnapshot, context_name: str | None = None) -> dict[str, str | None]:
    parts = playback_context_parts(state)
    fallback_name = state.album
    name = context_name or parts["name"]
    if parts["type"] != "playlist":
        name = parts["name"] or fallback_name
    display_name = name or fallback_name
    context = {
        "type": parts["type"],
        "uri": parts["uri"],
        "id": parts["id"],
        "name": name,
        "display_name": display_name,
        "fallback_name": fallback_name,
    } | shown_names(display_name, playlist=parts["type"] == "playlist")
    return context


def knob_snapshot(
    *,
    version: int,
    state: PlaybackSnapshot | None,
    base_url: str,
    spotify_configured: bool,
    art_options: ArtOptions,
    art_hash: str | None = None,
    context_name: str | None = None,
    saved_of: Callable[[str | None], bool | None] | None = None,
) -> dict[str, Any]:
    updated_at_ms = int(time.time() * 1000)
    if state is None:
        snapshot = {
            "version": version,
            "payload_hash": stable_hash({"state": None}),
            "playback_hash": stable_hash({"playback": None}),
            "art_hash": stable_hash({"art": None}),
            "is_playing": False,
            "progress_ms": None,
            "duration_ms": None,
            "track": None,
            "next_track": None,
            "previous_track": None,
            "context": None,
            "device": None,
            "modes": {"shuffle": None, "repeat": None},
            "art": None,
            "server": {
                "ok": True,
                "spotify_configured": spotify_configured,
                "updated_at_ms": updated_at_ms,
            },
            "upcoming": [],
        }
        return snapshot

    artist_text = ", ".join(state.artists)
    context = knob_context(state, context_name)
    device = {
        "id": state.device_id,
        "name": state.device_name,
        "type": state.device_type,
        "is_active": state.device_is_active,
        "is_restricted": None,
        "can_control_playback": bool(state.device_id),
        "can_skip_next": bool(state.device_id),
        "can_skip_previous": bool(state.device_id),
        "volume_percent": state.device_volume_percent,
        "volume_control_supported": state.volume_control_supported,
    }
    track = {
        "id": state.item_id,
        "uri": state.item_uri,
        "title": state.title,
        "artists": state.artists,
        "artist_text": artist_text,
        "album": state.album,
        "saved": state.item_saved,
    } | shown_names(state.title, state.artists)
    modes = {"shuffle": state.shuffle_state, "repeat": state.repeat_state}
    art = knob_art_payload(state, base_url, art_options)
    next_track = knob_cached_track_payload(state.next_track, base_url, art_options)
    previous_track = knob_cached_track_payload(state.previous_track, base_url, art_options)
    if saved_of is not None:
        # The key is left out when nobody knows.
        next_track, previous_track = with_heart(next_track, saved_of), with_heart(previous_track, saved_of)
    # Without `art`, to keep the message small. The pictures of these songs are in `scene`.
    upcoming = [track | shown_names(track.get("title"), track.get("artists")) for track in state.upcoming]
    if saved_of is not None:
        upcoming = [with_heart(track, saved_of) for track in upcoming]

    playback_hash = stable_hash(
        {
            "is_playing": state.is_playing,
            "progress_ms": state.progress_ms,
            "duration_ms": state.duration_ms,
            "track": track,
            "next_track": next_track,
            "previous_track": previous_track,
            "context": context,
            "device": device,
            "modes": modes,
        }
        | ({"upcoming": upcoming} if upcoming else {})
    )
    final_art_hash = art_hash or stable_hash(art)
    if art is not None:
        art["hash"] = final_art_hash
    payload_hash = stable_hash({"playback_hash": playback_hash, "art_hash": final_art_hash})

    return {
        "version": version,
        "payload_hash": payload_hash,
        "playback_hash": playback_hash,
        "art_hash": final_art_hash,
        "is_playing": state.is_playing,
        "progress_ms": state.progress_ms,
        "duration_ms": state.duration_ms,
        "track": track,
        "next_track": next_track,
        "previous_track": previous_track,
        "context": context,
        "device": device,
        "modes": modes,
        "art": art,
        "server": {
            "ok": True,
            "spotify_configured": spotify_configured,
            "updated_at_ms": updated_at_ms,
        },
        # At the end, because older firmware takes the first field with a name.
        "upcoming": upcoming,
    }


def with_heart(track: dict[str, Any] | None, saved_of: Callable[[str | None], bool | None]) -> dict[str, Any] | None:
    saved = saved_of(track.get("id")) if track is not None else None
    return track if saved is None else track | {"saved": saved}


def knob_cached_track_payload(
    track: dict[str, Any] | None,
    base_url: str,
    options: ArtOptions,
) -> dict[str, Any] | None:
    if track is None:
        return None

    cached_track = dict(track)
    album_art_id = cached_track.get("album_art_id")
    if isinstance(album_art_id, str) and album_art_id:
        cached_track["art"] = {
            "id": album_art_id,
            "version": art_version(album_art_id, options),
            "url": (
                f"{base_url.rstrip('/')}/v1/art/{album_art_id}.rgb565"
                f"?size={options.size}&swap=lvgl&variant={options.variant}"
            ),
            "width": options.size,
            "height": options.size,
            "format": "rgb565",
            "byte_order": options.byte_order,
            "content_length": options.size * options.size * 2,
        }
    else:
        cached_track["art"] = None
    return cached_track | shown_names(cached_track.get("title"), cached_track.get("artists"))


def knob_art_payload(
    state: PlaybackSnapshot,
    base_url: str,
    options: ArtOptions,
) -> dict[str, Any] | None:
    if not state.album_art_id:
        return None
    version = art_version(state.album_art_id, options)
    return {
        "id": state.album_art_id,
        "version": version,
        "variant": options.variant,
        "url": (
            f"{base_url.rstrip('/')}/v1/knob/art/current.rgb565"
            f"?size={options.size}&format=rotary-lvgl&variant={options.variant}"
        ),
        "width": options.size,
        "height": options.size,
        "format": "rgb565",
        "byte_order": options.byte_order,
        "content_length": options.size * options.size * 2,
    }


def stable_hash(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    return hashlib.sha256(encoded).hexdigest()
