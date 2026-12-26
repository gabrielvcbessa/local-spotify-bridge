"""Library and playlist payloads for the knob."""

from typing import Any

from . import device_targets, runtime, scene
from .knob_mqtt import envelope, library_item_payload, library_page_payload, library_root_payload
from .models import CompactPage
from .mqtt_commands import playlist_id_from_uri
from .spotify import SpotifyClient, compact_playlists, compact_recent_tracks, compact_tracks
from .tidy_names import shown_names


# The order of all playlists, as last read. It gives the playing one its number in the list.
playlist_uris: list[str] = []


async def refresh_library_and_publish(client: SpotifyClient) -> None:
    root_payload = await build_library_root_payload(client)
    await runtime.broker.publish_mqtt_retained("library/root", root_payload)
    playlists_payload = await build_full_playlists_payload(client, offset=0, limit=6)
    await runtime.broker.publish_mqtt_retained("library/playlists", playlists_payload)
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


async def build_library_root_payload(client: SpotifyClient) -> dict[str, Any]:
    playlists_payload = await client.playlists(limit=1, offset=0)
    saved_payload = await client.saved_tracks(limit=1, offset=0)
    recent_payload = await client.recently_played_tracks(limit=1)
    devices = device_targets.cached_devices or []
    return library_root_payload(
        version=runtime.broker.version,
        playlist_total=playlists_payload.get("total") if isinstance(playlists_payload, dict) else None,
        saved_total=saved_payload.get("total") if isinstance(saved_payload, dict) else None,
        recent_total=len(recent_payload.get("items", [])) if isinstance(recent_payload, dict) else None,
        device_total=len(devices),
    )


async def fetch_all_playlists(client: SpotifyClient) -> dict[str, Any]:
    global playlist_uris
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

    items = sort_playlist_items(items)
    playlist_uris = [item.get("uri") or "" for item in items]
    return {
        "items": items,
        "limit": len(items),
        "offset": 0,
        "total": total if total is not None else len(items),
        "next": None,
    }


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
    compact = compact_playlists(await fetch_all_playlists(client))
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
        "items": [library_item_payload(item, offset + slot) for slot, item in enumerate(window)],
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
        compact = as_played(compact_tracks(await client.playlist_tracks(playlist_id, limit=limit, offset=offset)))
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
