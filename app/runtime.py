"""Shared objects and helpers of the running bridge.

Other modules read these as `runtime.<name>`, so there is one place to replace them in tests.
"""

import json
import logging
import math
import subprocess
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request

from .art import ArtCache
from .broker import ConnectionBroker
from .config import get_settings
from .context_cache import PlaylistNameCache
from .cover_pictures import CoverPictures
from .firmware_updates import FirmwareStore
from .learned import Learned
from .mqtt_contract import mqtt_backend_capabilities
from .profiles import bridge_profile_registry
from .speaker_suggestion import SpeakerSuggestion
from .recent_playlists import RecentPlaylists
from .spotify import SpotifyAuthNotConfigured, SpotifyClient, SpotifyNotConfigured, SpotifyPaused, limit_patience
from .store import RuntimeStore
from .telemetry import telemetry


logger = logging.getLogger(__name__)
settings = get_settings()
telemetry.configure(
    max_events=settings.debug_telemetry_max_events,
    retention_seconds=settings.debug_telemetry_retention_seconds,
)
store = RuntimeStore(settings)
spotify = SpotifyClient(settings, store)
broker = ConnectionBroker(settings)


def has_active_consumers() -> bool:
    return broker.has_active_consumers(ttl_seconds=settings.active_consumer_ttl_seconds)


art_cache = ArtCache(settings)
playlist_name_cache = PlaylistNameCache()
cover_pictures = CoverPictures(settings, lambda url: spotify.fetch_image(url))
speaker_suggestion = SpeakerSuggestion(settings)
recent_playlists = RecentPlaylists(settings)
learned = Learned(settings.data_path, broker.editions, broker.context_starts, playlist_name_cache)
firmware_store = FirmwareStore(settings)
STARTED_AT = time.monotonic()


def spotify_client() -> SpotifyClient:
    return spotify


def bridge_broker() -> ConnectionBroker:
    return broker


# A pause that Spotify asks for may hold a command back this long. A later one would surprise whoever pressed.
COMMAND_PATIENCE_SECONDS = 2.0


async def running_command() -> AsyncIterator[None]:
    """For the REST endpoints that change the playback: looks at the player from before them do not count."""
    limit_patience(COMMAND_PATIENCE_SECONDS)
    broker.forget_settled()
    with broker.command_runs():
        yield


def runtime_store() -> RuntimeStore:
    return store


def translate_spotify_error(exc: Exception) -> HTTPException:
    if isinstance(exc, SpotifyNotConfigured):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, SpotifyAuthNotConfigured):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, SpotifyPaused):
        return HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": str(math.ceil(exc.seconds))})
    status_code = getattr(getattr(exc, "response", None), "status_code", 502)
    detail: Any = str(exc)
    try:
        detail = exc.response.json()
    except Exception:
        pass
    return HTTPException(status_code=status_code, detail=detail)


def bridge_build_info() -> dict[str, Any]:
    commit = settings.bridge_build_commit.strip()
    ref = settings.bridge_build_ref.strip()
    source = settings.bridge_build_source.strip()
    build_file = Path(__file__).with_name("_build.json")
    if not commit and build_file.exists():
        try:
            payload = json.loads(build_file.read_text(encoding="utf-8"))
            commit = str(payload.get("commit") or "").strip()
            ref = ref or str(payload.get("ref") or "").strip()
            source = source or str(payload.get("source") or "").strip()
        except (OSError, ValueError, TypeError):
            pass
    if not commit:
        try:
            commit = subprocess.check_output(
                ["git", "rev-parse", "HEAD"],
                cwd=Path(__file__).resolve().parents[1],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=0.5,
            ).strip()
            source = source or "git"
        except (OSError, subprocess.SubprocessError):
            source = source or "unknown"
    if not ref and source == "git":
        try:
            ref = subprocess.check_output(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=Path(__file__).resolve().parents[1],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=0.5,
            ).strip()
        except (OSError, subprocess.SubprocessError):
            ref = ""
    return {
        "commit": commit or "unknown",
        "ref": ref or "unknown",
        "source": source or "environment",
    }


def active_profile_registry() -> dict[str, Any]:
    return bridge_profile_registry(settings)


def backend_capabilities() -> dict[str, Any]:
    return mqtt_backend_capabilities(active_profile_registry())


def state_payload(state, request: Request) -> dict[str, Any]:
    payload = state.model_dump(mode="json")
    if state.album_art_id:
        payload["knob_art_url"] = (
            f"{public_base_url(request)}/v1/knob/art/current.rgb565"
            f"?size={settings.mqtt_knob_art_size}&format=rotary-lvgl&variant=player-bg"
        )
        payload["knob_art_version"] = state.album_art_id
    return payload


def public_base_url(request: Request) -> str:
    if settings.public_base_url:
        return settings.public_base_url.rstrip("/")
    return str(request.base_url).rstrip("/")
