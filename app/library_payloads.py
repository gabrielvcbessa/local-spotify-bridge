"""Library and playlist payloads for the knob."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from . import device_targets, runtime, scene
from .knob_mqtt import envelope, library_item_payload, library_page_payload, library_root_payload
from .models import CompactPage
from .mqtt_commands import playlist_id_from_uri
from .spotify import (
    SpotifyClient,
    compact_playlists,
    compact_recent_tracks,
    compact_track_preview,
    compact_tracks,
)
from .tidy_names import shown_names


FIRST_WINDOW = 6
# An answer from memory is followed by a new look at Spotify when it is older than this.
PLAYLISTS_FRESH_SECONDS = 30.0
TOTALS_FRESH_SECONDS = 300.0


@dataclass
class ReadPlaylists:
    """The playlists as Spotify last gave them, sorted, before the recent ones go to the top."""

    items: list[dict[str, Any]] = field(default_factory=list)
    total: int = 0
    # What the knob last asked for from the start of the list. None is the whole list.
    window: int | None = FIRST_WINDOW
    # On the monotonic clock. None before the first time.
    read_at: float | None = None
    # How many songs are liked, how many recent ones there are, and when that was asked.
    totals: tuple[int | None, int | None] | None = None
    totals_at: float = 0.0
    renewing: set[str] = field(default_factory=set)
    renewal_failed_at: dict[str, float] = field(default_factory=dict)


# The order of all playlists, as last sent. It gives the playing one its number in the list.
playlist_uris: list[str] = []
read_playlists = ReadPlaylists()


async def refresh_library_and_publish(client: SpotifyClient) -> None:
    await fetch_all_playlists(client)
    await fetch_totals(client)
    await runtime.broker.publish_mqtt_retained("library/root", root_payload_now())
    payload = playlists_payload(request_id=None, offset=0, limit=read_playlists.window)
    await runtime.broker.publish_mqtt_retained("library/playlists", payload)
    await scene.publish_scene(runtime.broker.current_state)
    page_payload = await build_library_page_payload(
        client,
        request_id=None,
        page=0,
        kind="playlists",
        offset=0,
        limit=3,
    )
    await runtime.broker.publish_mqtt_retained("library/page", page_payload)


# After a failure. Otherwise every question in the meantime would ask Spotify again.
RENEW_AGAIN_SECONDS = 15.0


def renew(what: str, work: Callable[[], Awaitable[None]]) -> None:
    """In the background, and only once at a time. The answer from memory has gone out already."""
    failed_at = read_playlists.renewal_failed_at.get(what)
    if what in read_playlists.renewing or (failed_at and time.monotonic() - failed_at < RENEW_AGAIN_SECONDS):
        return
    renewing = read_playlists.renewing
    renewing.add(what)

    async def run() -> None:
        try:
            await work()
        except Exception as exc:
            read_playlists.renewal_failed_at[what] = time.monotonic()
            runtime.broker.mark_spotify_error(exc)
        finally:
            renewing.discard(what)

    runtime.broker.run_in_background(run())


async def renew_playlists(client: SpotifyClient) -> None:
    old = read_playlists.items
    await fetch_all_playlists(client)
    if read_playlists.items != old:
        payload = playlists_payload(request_id=None, offset=0, limit=read_playlists.window)
        await runtime.broker.publish_mqtt_retained("library/playlists", payload)
        await runtime.broker.publish_mqtt_retained("library/root", root_payload_now())
        await scene.publish_scene(runtime.broker.current_state)


async def renew_totals(client: SpotifyClient) -> None:
    await fetch_totals(client)
    await runtime.broker.publish_mqtt_retained("library/root", root_payload_now())


async def fetch_totals(client: SpotifyClient) -> None:
    saved, recent = await asyncio.gather(client.saved_tracks(limit=1, offset=0), client.recently_played_tracks(limit=1))
    read_playlists.totals = (
        saved.get("total") if isinstance(saved, dict) else None,
        len(recent.get("items", [])) if isinstance(recent, dict) else None,
    )
    read_playlists.totals_at = time.monotonic()


async def build_library_root_payload(client: SpotifyClient) -> dict[str, Any]:
    """Only totals. After the first time they come from memory, and are renewed after the answer."""
    if read_playlists.totals is None:
        if read_playlists.read_at is None:
            first, _ = await asyncio.gather(client.playlists(limit=1, offset=0), fetch_totals(client))
            return root_payload_now(first.get("total") if isinstance(first, dict) else None)
        await fetch_totals(client)
    elif time.monotonic() - read_playlists.totals_at > TOTALS_FRESH_SECONDS:
        renew("totals", lambda: renew_totals(client))
    if read_playlists.read_at is None:
        renew("playlists", lambda: renew_playlists(client))
    return root_payload_now()


def root_payload_now(playlist_total: int | None = None) -> dict[str, Any]:
    saved_total, recent_total = read_playlists.totals or (None, None)
    return library_root_payload(
        version=runtime.broker.version,
        playlist_total=read_playlists.total if read_playlists.read_at is not None else playlist_total,
        saved_total=saved_total,
        recent_total=recent_total,
        device_total=len(device_targets.cached_devices or []),
    )


async def fetch_all_playlists(client: SpotifyClient) -> dict[str, Any]:
    limit = 50
    offset = 0
    total: int | None = None
    items: list[dict[str, Any]] = []

    while True:
        payload = await client.playlists(limit=limit, offset=offset)
        page_items = payload.get("items", []) if isinstance(payload, dict) else []
        items.extend([item for item in page_items if isinstance(item, dict)])
        if total is None and isinstance(payload, dict) and isinstance(payload.get("total"), int):
            total = payload["total"]
        next_url = payload.get("next") if isinstance(payload, dict) else None
        if not page_items:
            break
        offset += len(page_items)
        if not next_url:
            break
        if total is not None and offset >= total:
            break

    read_playlists.items = sort_playlist_items(items)
    read_playlists.total = total if total is not None else len(items)
    read_playlists.read_at = time.monotonic()
    return {
        "items": read_playlists.items,
        "limit": len(items),
        "offset": 0,
        "total": read_playlists.total,
        "next": None,
    }


def playlist_version(uri: str) -> str | None:
    """Spotify's mark for the present state of a playlist, from the list that is read anyway."""
    return next((item.get("snapshot_id") for item in read_playlists.items if item.get("uri") == uri), None)


def first_songs(payload: Any) -> list[dict[str, Any]]:
    """The songs at the top, as long as it is certain that they play."""
    songs = []
    for entry in (payload.get("items") if isinstance(payload, dict) else None) or []:
        track = (entry.get("track") or entry.get("item")) if isinstance(entry, dict) else None
        song = compact_track_preview(track)
        if song is None or not song["id"] or track.get("is_local"):
            break
        if track.get("is_playable") is not False:
            songs.append(song)
    return songs


def last_playlist() -> dict[str, Any] | None:
    """The playlist that played last, if it is still in the library."""
    last = runtime.recent_playlists.last
    return next((item for item in read_playlists.items if last and item.get("uri") == last), None)


def may_change_order() -> bool:
    """Firmware can look up a chosen row in the newest list, so rows must not move under the finger.

    That is firmware which reports its display and does not say that it holds its own copy of an open list. Older
    firmware always starts what it showed, by uri.
    """
    availability = runtime.broker.last_mqtt_availability
    if not isinstance(availability, dict) or "display" not in availability or availability.get("holds_lists") is True:
        return True
    return runtime.broker.knob_display_state() != "active"


def wanted_top() -> list[str]:
    """The playlist that plays, and the two that played last before it."""
    known = [item.get("uri") for item in read_playlists.items]
    recent = runtime.recent_playlists
    return ([recent.current] if recent.current in known else []) + list(recent.before(known))


def recent_first(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    global playlist_uris
    if may_change_order():
        runtime.recent_playlists.set_top(wanted_top())
    top = runtime.recent_playlists.top
    places = {uri: place for place, uri in enumerate(top)}
    ordered = sorted(items, key=lambda item: places.get(item.get("uri"), len(top)))
    playlist_uris = [item.get("uri") or "" for item in ordered]
    return ordered


async def update_order() -> None:
    """Send the list again when its order is out of date and may change. Asks Spotify nothing."""
    if not read_playlists.items or not may_change_order() or wanted_top() == runtime.recent_playlists.top:
        return
    payload = playlists_payload(request_id=None, offset=0, limit=read_playlists.window)
    await runtime.broker.publish_mqtt_retained("library/playlists", payload)
    await scene.publish_scene(runtime.broker.current_state)


def sort_playlist_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if runtime.settings.spotify_playlist_sort == "alpha":
        return sorted(items, key=lambda item: ((item.get("name") or "Untitled playlist").casefold(), item.get("id") or ""))
    return items


async def build_full_playlists_payload(
    client: SpotifyClient,
    request_id: str | None = None,
    *,
    offset: int = 0,
    limit: int | None = None,
) -> dict[str, Any]:
    """From memory after the first time. A list that is not quite new is read again after the answer.

    Firmware for which rows must not move gets a new list first, as `may_change_order` tells.
    """
    if read_playlists.read_at is None or not may_change_order():
        await fetch_all_playlists(client)
    elif time.monotonic() - read_playlists.read_at > PLAYLISTS_FRESH_SECONDS:
        renew("playlists", lambda: renew_playlists(client))
    return playlists_payload(request_id=request_id, offset=offset, limit=limit)


def playlists_payload(*, request_id: str | None, offset: int, limit: int | None) -> dict[str, Any]:
    items = recent_first(read_playlists.items)
    compact = compact_playlists({"items": items, "limit": len(items), "offset": 0, "total": read_playlists.total})
    marks = runtime.recent_playlists.before(playlist_uris)
    offset = max(0, offset)
    end = None if limit is None else offset + max(1, limit)
    window = compact.items[offset:end]
    payload = {
        "request_id": request_id,
        "kind": "playlists",
        "title": "Playlists",
        "sort_order": runtime.settings.spotify_playlist_sort,
        "total": compact.total,
        "offset": offset,
        "limit": len(window),
        "next_offset": offset + len(window) if offset + len(window) < compact.total else None,
        "items": [
            library_item_payload(item, offset + slot) | ({"recent": marks[item.uri]} if item.uri in marks else {})
            for slot, item in enumerate(window)
        ],
    }
    return envelope(version=runtime.broker.version, payload=payload, hash_payload={k: v for k, v in payload.items() if k != "request_id"})


def as_played(page: CompactPage) -> CompactPage:
    return runtime.broker.editions.dress(page)


async def build_library_page_payload(
    client: SpotifyClient,
    *,
    request_id: str | None,
    page: int,
    kind: str,
    offset: int,
    limit: int,
    parent_uri: str | None = None,
) -> dict[str, Any]:
    if kind == "playlists":
        compact = compact_playlists(await client.playlists(limit=limit, offset=offset))
        return library_page_payload(
            version=runtime.broker.version,
            request_id=request_id,
            page=page,
            kind=kind,
            title="Playlists",
            compact=compact,
        )

    if kind == "saved_tracks":
        compact = as_played(compact_tracks(await client.saved_tracks(limit=limit, offset=offset)))
        return library_page_payload(
            version=runtime.broker.version,
            request_id=request_id,
            page=page,
            kind=kind,
            title="Saved",
            compact=compact,
        )

    if kind == "recent_tracks":
        compact = as_played(
            compact_recent_tracks(await client.recently_played_tracks(limit=50), limit=limit, offset=offset)
        )
        return library_page_payload(
            version=runtime.broker.version,
            request_id=request_id,
            page=page,
            kind=kind,
            title="Recent",
            compact=compact,
        )

    if kind == "playlist_tracks":
        playlist_id = playlist_id_from_uri(parent_uri)
        if not playlist_id:
            raise ValueError("playlist_tracks requires parent_uri spotify:playlist:{id}.")
        playlist_name = await client.playlist_name(playlist_id)
        payload = await client.playlist_tracks(playlist_id, limit=limit, offset=offset)
        if offset == 0:
            runtime.broker.context_starts.read(parent_uri, first_songs(payload))
        compact = as_played(compact_tracks(payload))
        parent = {"id": playlist_id, "uri": parent_uri, "title": playlist_name or "Playlist"}
        parent |= shown_names(playlist_name, key="display_name", playlist=True)
        return library_page_payload(
            version=runtime.broker.version,
            request_id=request_id,
            page=page,
            kind=kind,
            title=playlist_name or "Playlist",
            compact=compact,
            parent=parent,
        )

    if kind == "devices":
        return await device_targets.build_devices_page_payload(client, request_id=request_id, page=page, offset=offset, limit=limit, refresh=True)

    raise ValueError(f"Unsupported library page kind: {kind}")
