import base64
import asyncio
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter
from typing import Any
from urllib.parse import unquote_plus, urlencode

import httpx

from .config import Settings
from .context_starts import UPCOMING_TRACKS
from .editions import is_episode, linked_from, recording_code, same_recording
from .hearts import Hearts, can_have_heart
from .image_fetch import fetch_image
from .journal import journal, readable
from .models import CompactLibraryItem, CompactPage, PlaybackSnapshot
from .play_history import HISTORY_LIMIT, is_same_song, older_tracks, track_preview_from_snapshot
from .rate_limit import SpotifyRateLimiter
from .store import RuntimeStore
from .telemetry import running_command, telemetry



# A new connection costs three journeys to Spotify. The default of five seconds is as long as the gap between two polls.
CONNECTIONS = httpx.Limits(max_connections=100, max_keepalive_connections=10, keepalive_expiry=120.0)


class SpotifyNotConfigured(RuntimeError):
    pass


class SpotifyAuthNotConfigured(RuntimeError):
    pass


class SpotifyPaused(RuntimeError):
    """Spotify wants no requests for longer than this command can wait. Nothing was sent."""

    def __init__(self, seconds: float) -> None:
        super().__init__(f"Spotify asks for a pause of {seconds:.0f} more seconds")
        self.seconds = seconds


# Per task: a command does not wait long for the end of a pause, because nobody expects it any more by then.
_patience: ContextVar[float | None] = ContextVar("spotify_patience", default=None)


def limit_patience(seconds: float | None) -> None:
    """For the rest of this task."""
    _patience.set(seconds)


@contextmanager
def patience(seconds: float | None) -> Iterator[None]:
    token = _patience.set(seconds)
    try:
        yield
    finally:
        _patience.reset(token)


def response_preview(response: httpx.Response | None) -> str | None:
    if response is None or not response.content:
        return None
    try:
        return response.text
    except Exception:
        return f"<{len(response.content)} binary bytes>"


# The player can name the old state for a moment.
ALREADY_PAUSES = (0.0, 0.4)
LATE_SWITCH_SECONDS = 3.0
LATE_SWITCH_PAUSES = (0.3, 0.5, 0.7)
# A token this young that is refused is no better the next time. The login itself is the problem.
NEW_TOKEN_SECONDS = 60.0


class SpotifyClient:
    def __init__(
        self,
        settings: Settings,
        store: RuntimeStore | None = None,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._http = http or httpx.AsyncClient(timeout=20, limits=CONNECTIONS)
        # Gives a song the name with which it was announced; see `Editions.as_announced`.
        self.as_announced: Callable[[PlaybackSnapshot], PlaybackSnapshot] = lambda state: state
        self.hearts = Hearts()
        # The last "play" or "pause" that Spotify accepted, and when.
        self._switched = (True, float("-inf"))
        self._access_token: str | None = None
        self._token_fetched_at = float("-inf")
        self._token_expires_at = 0.0
        self._rate_limiters: dict[str, SpotifyRateLimiter] = {}
        self._default_rate_limiter = SpotifyRateLimiter(
            window_seconds=settings.spotify_rate_limit_window_seconds,
            soft_requests_per_window=settings.spotify_rate_limit_soft_requests_per_window,
            soft_ratio=settings.spotify_rate_limit_soft_ratio,
            backoff_multiplier=settings.spotify_rate_limit_backoff_multiplier,
            max_poll_interval_seconds=settings.spotify_rate_limit_max_poll_interval_seconds,
            retry_after_padding_seconds=settings.spotify_rate_limit_retry_after_padding_seconds,
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def _token(self) -> str:
        refresh_token = self.refresh_token
        if not self._settings.spotify_auth_configured or not refresh_token:
            raise SpotifyNotConfigured(
                "Set SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET, and SPOTIFY_REFRESH_TOKEN."
            )

        if self._access_token and time.time() < self._token_expires_at - 30:
            return self._access_token

        auth = base64.b64encode(
            f"{self._settings.spotify_client_id}:{self._settings.spotify_client_secret}".encode()
        ).decode()
        response = await self._http.post(
            "https://accounts.spotify.com/api/token",
            headers={"Authorization": f"Basic {auth}"},
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
        )
        response.raise_for_status()
        payload = response.json()
        self._access_token = payload["access_token"]
        self._token_fetched_at = time.monotonic()
        self._token_expires_at = time.time() + int(payload.get("expires_in", 3600))
        return self._access_token

    @property
    def refresh_token(self) -> str:
        if self._store is not None:
            stored = self._store.get_refresh_token()
            if stored:
                return stored
        return self._settings.spotify_refresh_token

    @property
    def refresh_token_source(self) -> str:
        if self._store is not None and self._store.get_refresh_token():
            return "runtime"
        if self._settings.spotify_refresh_token:
            return "environment"
        return "none"

    @property
    def spotify_configured(self) -> bool:
        return bool(self._settings.spotify_auth_configured and self.refresh_token)

    def disconnect_runtime_credentials(self) -> bool:
        if self._store is not None:
            self._store.clear_refresh_token()
        self._access_token = None
        self._token_expires_at = 0.0
        return bool(self._settings.spotify_refresh_token)

    def next_poll_interval(self, base_interval_seconds: float, group: str = "playback") -> float:
        return self._rate_limiter_for(group).poll_interval(base_interval_seconds)

    def rate_limit_status(self, base_poll_interval_seconds: float, group: str = "playback") -> dict[str, object]:
        status = self._rate_limiter_for(group).status(base_poll_interval_seconds)
        status["group"] = group
        return status

    def rate_limit_statuses(self, base_poll_interval_seconds_by_group: dict[str, float]) -> dict[str, object]:
        groups = {
            group: self.rate_limit_status(base_interval, group)
            for group, base_interval in base_poll_interval_seconds_by_group.items()
        }
        playback = groups.get("playback", self.rate_limit_status(0, "playback")).copy()
        playback["groups"] = groups
        return playback

    def authorize_url(self, state: str | None = None) -> str:
        if not self._settings.spotify_auth_configured:
            raise SpotifyAuthNotConfigured("Set SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET.")

        params = {
            "client_id": self._settings.spotify_client_id,
            "response_type": "code",
            "redirect_uri": self._settings.spotify_redirect_uri,
            "scope": " ".join(self._settings.spotify_scope_list),
            "show_dialog": "true",
        }
        if state:
            params["state"] = state
        return f"https://accounts.spotify.com/authorize?{urlencode(params)}"

    async def exchange_code(self, code: str) -> dict[str, Any]:
        if not self._settings.spotify_auth_configured:
            raise SpotifyAuthNotConfigured("Set SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET.")

        auth = base64.b64encode(
            f"{self._settings.spotify_client_id}:{self._settings.spotify_client_secret}".encode()
        ).decode()
        response = await self._http.post(
            "https://accounts.spotify.com/api/token",
            headers={"Authorization": f"Basic {auth}"},
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self._settings.spotify_redirect_uri,
            },
        )
        response.raise_for_status()
        payload = response.json()
        refresh_token = payload.get("refresh_token")
        if refresh_token and self._store is not None:
            self._store.set_refresh_token(refresh_token)
            self._access_token = payload.get("access_token")
            self._token_expires_at = time.time() + int(payload.get("expires_in", 3600))
        return payload

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        expected_statuses: set[int] | None = None,
    ) -> Any:
        try:
            return await self._request(method, path, params, json, expected_statuses)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 401 or not self._drop_token(exc.request.headers.get("Authorization")):
                raise
        # Spotify carried nothing out, so with a new token even a skip can safely be sent again.
        return await self._request(method, path, params, json, expected_statuses)

    def _drop_token(self, refused: str | None) -> bool:
        """Forget a token that Spotify no longer accepts. False when the one just fetched was refused as well."""
        if self._access_token is None or refused != f"Bearer {self._access_token}":
            return True  # Somebody else has already dropped it.
        if time.monotonic() - self._token_fetched_at < NEW_TOKEN_SECONDS:
            return False
        self._access_token = None
        return True

    async def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None,
        json: dict[str, Any] | None,
        expected_statuses: set[int] | None,
    ) -> Any:
        expected = expected_statuses or {200}
        token = await self._token()
        group = self._rate_limit_group(method, path)
        limiter = self._rate_limiter_for(group)
        wait_seconds = limiter.wait_seconds()
        limit = _patience.get()
        if limit is not None and wait_seconds > limit:
            journal.record("not_sent", problem=True, request=f"{method.upper()} {path}", params=params, reason="spotify_limit", wait_ms=round(wait_seconds * 1000))
            raise SpotifyPaused(wait_seconds)
        if wait_seconds > 0:
            await asyncio.sleep(wait_seconds)
        limiter.record_request()
        started_at = perf_counter()
        response: httpx.Response | None = None
        error: str | None = None
        failure: str | None = None
        cancelled = False
        command = running_command.get() if method.upper() != "GET" else None
        if command is not None:
            command.request_sent()
        try:
            response = await self._http.request(
                method,
                f"https://api.spotify.com/v1{path}",
                headers={"Authorization": f"Bearer {token}"},
                params=params,
                json=json,
            )
            limiter.record_response(
                response.status_code,
                response.headers.get("Retry-After"),
            )
            if response.status_code not in expected:
                if response.is_error:
                    response.raise_for_status()
                if method.upper() != "GET":
                    return None
            if command is not None:
                command.request_accepted()
            if response.status_code == 204 or not response.content or not response.content.strip():
                return None
            return response.json()
        except asyncio.CancelledError:
            cancelled = True  # A newer command made the question pointless. That is no failure of Spotify.
            raise
        except Exception as exc:
            error = str(exc)
            failure = type(exc).__name__
            raise
        finally:
            took_ms = (perf_counter() - started_at) * 1000
            asks_only = method.upper() == "GET"
            went_well = error is None or cancelled
            journal.record(
                "spotify",
                problem=not went_well,
                request=f"{method.upper()} {path}",
                params=params,
                body=json,
                status=response.status_code if response is not None else None,
                # What the player says is in `player` and `speakers`, when it changes.
                answer=None if asks_only and went_well else readable(response_preview(response)),
                error=f"{failure}: {error}" if failure else None,
                cancelled=cancelled or None,
                waited_ms=round(wait_seconds * 1000) or None,
                ms=round(took_ms),
            )
            telemetry.record_spotify_api(
                method=method,
                path=path,
                status_code=response.status_code if response is not None else None,
                latency_ms=took_ms,
                wait_seconds=wait_seconds,
                retry_after=response.headers.get("Retry-After") if response is not None else None,
                error=error,
                detail=response_preview(response),
                cancelled=cancelled,
            )

    def _rate_limiter_for(self, group: str) -> SpotifyRateLimiter:
        if group not in self._rate_limiters:
            self._rate_limiters[group] = SpotifyRateLimiter(
                window_seconds=self._default_rate_limiter.window_seconds,
                soft_requests_per_window=self._default_rate_limiter.soft_requests_per_window,
                soft_ratio=self._default_rate_limiter.soft_ratio,
                backoff_multiplier=self._default_rate_limiter.backoff_multiplier,
                max_poll_interval_seconds=self._default_rate_limiter.max_poll_interval_seconds,
                retry_after_padding_seconds=self._default_rate_limiter.retry_after_padding_seconds,
            )
        return self._rate_limiters[group]

    @staticmethod
    def _rate_limit_group(method: str, path: str) -> str:
        normalized_method = method.upper()
        if path == "/me/player/devices":
            return "devices"
        if path == "/me/playlists" or path.startswith("/playlists/"):
            return "playlists"
        if path == "/me/tracks":
            return "library"
        if normalized_method != "GET":
            return "commands"
        if path == "/me/player" or path == "/me/player/queue":
            return "playback"
        if path.startswith("/tracks/"):
            return "tracks"  # An extra. Its limit must not hold up the requests for the playback.
        return "other"

    async def current_playback(self) -> PlaybackSnapshot | None:
        state = await self.playback_state()
        return None if state is None else await self.completed(state)

    async def completed(self, state: PlaybackSnapshot, *, heart: bool = True) -> PlaybackSnapshot:
        """Whether the song is saved and what comes next, asked at the same time.

        Without `heart` only what comes next; the state keeps the heart that it has.
        """

        async def nothing() -> None:
            return None

        preload = self._settings.spotify_preload_next_enabled
        asked_at = time.monotonic()
        saved, following = await asyncio.gather(
            self.ask_hearts(state) if heart and state.item_id else nothing(),
            self.queue_tracks(state) if preload else nothing(),
        )
        if heart:
            state.item_saved = saved
            state.heart_asked_at = asked_at if saved is not None or not can_have_heart(state) else None
        # A queue that belongs to another song, or an empty answer, is asked again at the next look.
        state.queue_asked_at = asked_at if not preload or state.queue_fits else None
        state.queue_known = following is not None or not preload
        state.next_track, state.upcoming = (following[0], following[1:]) if following else (None, [])
        return state

    async def playback_state(self) -> PlaybackSnapshot | None:
        """Only the player state, in one request."""
        # Without this Spotify says of a podcast only that something plays.
        payload = await self.request(
            "GET", "/me/player", params={"additional_types": "track,episode"}, expected_statuses={200, 204}
        )
        return None if payload is None else self.as_announced(normalize_playback(payload))

    async def queue(self) -> Any:
        return await self.request("GET", "/me/player/queue")

    async def queue_tracks(self, state: PlaybackSnapshot | None = None) -> list[dict[str, Any]] | None:
        """The next song and those after it, as far as they are certain. None when the answer does not tell.

        With `state`, a queue that still belongs to another song counts only as far as it fits.
        """
        if state is not None:
            state.queue_fits = False
        try:
            payload = await self.queue()
        except httpx.HTTPStatusError:
            return None
        queue = payload.get("queue", []) if isinstance(payload, dict) else []
        playing = payload.get("currently_playing") if isinstance(payload, dict) else None
        fits = False
        if state is not None and not state.item_id and not state.item_uri and isinstance(playing, dict) and playing.get("id"):
            return None  # Nobody knows what plays, and this queue belongs to something else.
        if state is not None and state.item_id and isinstance(playing, dict) and playing.get("id"):
            # The queue can name another edition of the same song, with another id.
            song = {"uri": state.item_uri, "title": state.title, "artists": state.artists, "duration_ms": state.duration_ms}

            played = state.raw.get("item") if isinstance(state.raw, dict) else None
            ids = {state.item_id, played.get("id") if isinstance(played, dict) else None}

            def is_playing(item: Any) -> bool:
                if not isinstance(item, dict):
                    return False
                return item.get("id") in ids or same_recording(compact_track_preview(item) or {}, song)

            fits = is_playing(playing)
            if not fits and playing.get("name") != state.title:
                place = next((n for n, item in enumerate(queue) if is_playing(item)), None)
                fits = place is not None
                queue = queue[place + 1 :] if fits else []
        if state is not None:
            state.queue_fits = fits
            state.queue_left = 0 if fits and not queue else None
            state.queue_codes = {item["id"]: code for item in queue if (code := recording_code(item)) and item.get("id")}
        previews = [compact_track_preview(item) for item in queue]
        first = next((place for place, preview in enumerate(previews) if preview is not None), None)
        if first is None or first > 0:
            return [] if fits else None  # Something comes next that nobody can name. Never the one after it instead.
        following = [previews[0]]
        if not fits:
            return following  # Nobody said that this queue belongs to the song.
        known = [track_preview_from_snapshot(state)]
        if is_same_song(known[0], following[0]):
            return following  # The song that plays, again: with it Spotify repeats or fills up.
        known += following
        for preview in previews[1 : 1 + UPCOMING_TRACKS]:
            # Spotify fills a short queue up with the same songs again.
            if preview is None or any(is_same_song(track, preview) for track in known):
                break
            following.append(preview)
            known.append(preview)
        state.queue_left = len(following) if len(following) == len(queue) else None
        return following

    def may_ask_extras(self) -> bool:
        """No request that the bridge can do without while Spotify wants a pause from any of them."""
        return all(limiter.wait_seconds() <= 0 for limiter in self._rate_limiters.values())

    async def playable_track(self, track_id: str) -> dict[str, Any] | None:
        """The edition of this song that plays in the country of the account, in the form of `next_track`."""
        payload = await self.request("GET", f"/tracks/{track_id}", params={"market": "from_token"})
        track = compact_track_preview(payload)
        if track is None or not track["id"]:
            return None
        return track | {"album_uri": (payload.get("album") or {}).get("uri")}

    async def play(self, body: dict[str, Any] | None = None, device_id: str | None = None) -> None:
        params = {"device_id": device_id} if device_id else None

        async def ask() -> None:
            await self.request("PUT", "/me/player/play", params=params, json=body or {}, expected_statuses={204})

        await self._switch(True, ask, bare=not body and not device_id)

    async def pause(self, device_id: str | None = None) -> None:
        params = {"device_id": device_id} if device_id else None

        async def ask() -> None:
            await self.request("PUT", "/me/player/pause", params=params, expected_statuses={204})

        await self._switch(False, ask, bare=not device_id)

    async def _switch(self, playing: bool, ask: Callable[[], Awaitable[None]], *, bare: bool) -> None:
        """Spotify refuses "play" while music plays, for example when a skip has just started it, and "pause" in silence.

        Nobody who presses minds that, so it counts as done. A real refusal leaves the player as it was. But right
        after the opposite, the player may only be late: then the same is asked again. A refusal did nothing.
        """
        waits = iter(LATE_SWITCH_PAUSES)
        while True:
            try:
                await ask()
                self._switched = (playing, time.monotonic())
                return
            except httpx.HTTPStatusError as exc:
                if not bare or exc.response.status_code != 403:
                    raise
                was, at = self._switched
                pause = next(waits, None) if was is not playing and time.monotonic() - at < LATE_SWITCH_SECONDS else None
                if pause is None:
                    if await self._is_already(playing):
                        return
                    raise
            await asyncio.sleep(pause)

    async def _is_already(self, playing: bool) -> bool:
        for pause in ALREADY_PAUSES:
            await asyncio.sleep(pause)
            state = await self.playback_state()
            if state is not None and state.is_playing is playing:
                journal.record("already_so", playing=playing, speaker=state.device_name)
                return True
        return False

    async def next_track(self, device_id: str | None = None) -> None:
        params = {"device_id": device_id} if device_id else None
        await self.request("POST", "/me/player/next", params=params, expected_statuses={204})

    async def previous_track(self, device_id: str | None = None) -> None:
        params = {"device_id": device_id} if device_id else None
        await self.request("POST", "/me/player/previous", params=params, expected_statuses={204})

    async def transfer_playback(self, device_id: str, play: bool = True) -> None:
        await self.request(
            "PUT",
            "/me/player",
            json={"device_ids": [device_id], "play": play},
            expected_statuses={204},
        )

    async def seek(self, position_ms: int, device_id: str | None = None) -> None:
        params: dict[str, Any] = {"position_ms": position_ms}
        if device_id:
            params["device_id"] = device_id
        await self.request("PUT", "/me/player/seek", params=params, expected_statuses={204})

    async def set_volume(self, volume_percent: int, device_id: str | None = None) -> None:
        params: dict[str, Any] = {"volume_percent": volume_percent}
        if device_id:
            params["device_id"] = device_id
        await self.request("PUT", "/me/player/volume", params=params, expected_statuses={204})

    async def set_shuffle(self, enabled: bool, device_id: str | None = None) -> None:
        params: dict[str, Any] = {"state": str(enabled).lower()}
        if device_id:
            params["device_id"] = device_id
        await self.request("PUT", "/me/player/shuffle", params=params, expected_statuses={204})

    async def set_repeat(self, mode: str, device_id: str | None = None) -> None:
        if mode not in {"off", "context", "track"}:
            raise ValueError("repeat mode must be off, context, or track.")
        params: dict[str, Any] = {"state": mode}
        if device_id:
            params["device_id"] = device_id
        await self.request("PUT", "/me/player/repeat", params=params, expected_statuses={204})

    async def save_track(self, track_id: str) -> None:
        await self.request("PUT", "/me/tracks", params={"ids": track_id}, expected_statuses={200, 204})

    async def remove_saved_track(self, track_id: str) -> None:
        await self.request("DELETE", "/me/tracks", params={"ids": track_id}, expected_statuses={200, 204})

    async def ask_hearts(self, state: PlaybackSnapshot) -> bool | None:
        """Whether this song is liked. The same request asks about the songs near it."""
        songs = self.hearts.worth_asking(state)
        if not songs:
            return None
        self.hearts.asked(songs)
        answers = await self.tracks_are_saved(songs)
        if not can_have_heart(state):
            self.hearts.learn(answers)
            return None
        if not answers or state.item_id not in answers:
            return None
        self.hearts.learn(answers)
        played = state.raw.get("item") if isinstance(state.raw, dict) else None
        ids = (played.get("id"), linked_from(played)) if isinstance(played, dict) else ()
        held = self.hearts.held(state.item_id)
        return held if held is not None else self.hearts.of(state.item_id) or any(answers.get(song) for song in ids)

    async def tracks_are_saved(self, track_ids: list[str]) -> dict[str, bool]:
        """Empty when Spotify does not say."""
        try:
            payload = await self.request("GET", "/me/tracks/contains", params={"ids": ",".join(track_ids)})
        except httpx.HTTPStatusError:
            return {}
        return {song: bool(saved) for song, saved in zip(track_ids, payload, strict=False)} if isinstance(payload, list) else {}

    async def devices(self) -> Any:
        return await self.request("GET", "/me/player/devices")

    async def playlists(self, limit: int = 50, offset: int = 0) -> Any:
        return await self.request("GET", "/me/playlists", params={"limit": limit, "offset": offset})

    async def playlist_tracks(self, playlist_id: str, limit: int = 100, offset: int = 0) -> Any:
        return await self.request(
            "GET",
            f"/playlists/{playlist_id}/tracks",
            params={"limit": limit, "offset": offset},
        )

    async def playlist(self, playlist_id: str) -> Any:
        return await self.request(
            "GET",
            f"/playlists/{playlist_id}",
            params={"fields": "id,name,uri"},
        )

    async def playlist_name(self, playlist_id: str) -> str | None:
        try:
            payload = await self.playlist(playlist_id)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in {403, 404}:
                raise
            return await self.playlist_name_from_fallbacks(playlist_id)
        name = payload.get("name") if isinstance(payload, dict) else None
        if isinstance(name, str) and name:
            return name
        return await self.playlist_name_from_fallbacks(playlist_id)

    async def playlist_name_from_fallbacks(self, playlist_id: str) -> str | None:
        name = await self.playlist_name_from_user_library(playlist_id)
        if name:
            return name
        return await self.playlist_name_from_oembed(playlist_id)

    async def playlist_name_from_user_library(self, playlist_id: str, max_pages: int = 20) -> str | None:
        offset = 0
        limit = 50
        for _ in range(max_pages):
            payload = await self.playlists(limit=limit, offset=offset)
            items = payload.get("items", []) if isinstance(payload, dict) else []
            for item in items:
                if not isinstance(item, dict) or item.get("id") != playlist_id:
                    continue
                name = item.get("name")
                return name if isinstance(name, str) and name else None

            if not isinstance(payload, dict) or not payload.get("next") or len(items) < limit:
                return None
            offset += limit
        return None

    async def playlist_name_from_oembed(self, playlist_id: str) -> str | None:
        try:
            response = await self._http.get(
                "https://open.spotify.com/oembed",
                params={"url": f"https://open.spotify.com/playlist/{playlist_id}"},
            )
            response.raise_for_status()
        except httpx.HTTPError:
            return None

        payload = response.json()
        title = payload.get("title") if isinstance(payload, dict) else None
        return title if isinstance(title, str) and title else None

    async def saved_tracks(self, limit: int = 50, offset: int = 0) -> Any:
        return await self.request("GET", "/me/tracks", params={"limit": limit, "offset": offset})

    async def recently_played_tracks(self, limit: int = 50) -> Any:
        return await self.request("GET", "/me/player/recently-played", params={"limit": limit})

    async def older_tracks(self, state: PlaybackSnapshot) -> list[dict[str, Any]]:
        """The songs before this one in the same playlist or album, oldest first."""
        payload = await self.recently_played_tracks(limit=HISTORY_LIMIT)
        return older_tracks(payload, state, compact_track_preview)

    async def fetch_image(self, url: str) -> bytes:
        return await fetch_image(self._http, url, self._settings.image_allowed_host_list)


def compact_playlists(payload: dict[str, Any]) -> CompactPage:
    items = []
    for playlist in payload.get("items", []):
        images = playlist.get("images") or []
        owner = playlist.get("owner") or {}
        tracks = playlist.get("tracks") or {}
        items.append(
            CompactLibraryItem(
                id=playlist.get("id"),
                uri=playlist.get("uri"),
                title=playlist.get("name") or "Untitled playlist",
                subtitle=owner.get("display_name"),
                image_url=images[0]["url"] if images else None,
                track_count=tracks.get("total"),
                owner_name=owner.get("display_name"),
            )
        )
    return compact_page(payload, items)


def compact_tracks(payload: dict[str, Any]) -> CompactPage:
    items = []
    for entry in payload.get("items", []):
        track = entry.get("track") or entry
        shown = shown_fields(track)
        items.append(
            CompactLibraryItem(
                id=track.get("id"),
                uri=shown["uri"],
                title=shown["title"] or "Untitled track",
                subtitle=", ".join(shown["artists"]) or shown["album"],
                image_url=shown["album_art_url"],
                duration_ms=track.get("duration_ms"),
                explicit=track.get("explicit"),
                playable=track.get("is_playable"),
            )
        )
    return compact_page(payload, items)


def compact_recent_tracks(payload: dict[str, Any], *, limit: int, offset: int) -> CompactPage:
    page_items = payload.get("items", [])[offset : offset + limit]
    window_payload = {
        "items": page_items,
        "limit": limit,
        "offset": offset,
        "total": len(payload.get("items", [])),
        "next": offset + limit < len(payload.get("items", [])),
    }
    return compact_tracks(window_payload)


def compact_track_preview(track: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(track, dict) or track.get("type") not in ("track", "episode"):
        return None

    shown = shown_fields(track)
    return {
        "id": track.get("id"),
        "uri": shown["uri"],
        "title": shown["title"],
        "artists": shown["artists"],
        "artist_text": ", ".join(shown["artists"]),
        "album": shown["album"],
        "album_art_url": shown["album_art_url"],
        "album_art_id": spotify_image_id(shown["album_art_url"]),
        "duration_ms": track.get("duration_ms"),
    }


def shown_fields(item: dict[str, Any]) -> dict[str, Any]:
    """What a song and an episode have in common on a display. An episode has the name of its show as artist and album."""
    album = item.get("album") or {}
    artists = [artist.get("name", "") for artist in item.get("artists") or [] if artist.get("name")]
    images = album.get("images") or []
    title, uri, name = item.get("name"), item.get("uri"), album.get("name")
    if item.get("type") == "episode":
        show = item.get("show") or {}
        # Without `show`, as an episode in the list of a playlist can come, the fields of a song hold the same.
        name = show.get("name") or name
        artists = [show["name"]] if show.get("name") else artists or ([name] if name else [])
        images = item.get("images") or show.get("images") or images
        uri = uri or (f"spotify:episode:{item['id']}" if item.get("id") else None)
    return {
        "uri": uri,
        "title": title,
        "artists": artists,
        "album": name,
        "album_art_url": images[0]["url"] if images else None,
    }


def compact_page(payload: dict[str, Any], items: list[CompactLibraryItem]) -> CompactPage:
    limit = int(payload.get("limit") or len(items))
    offset = int(payload.get("offset") or 0)
    total = payload.get("total")
    next_offset = offset + limit if payload.get("next") else None
    return CompactPage(items=items, limit=limit, offset=offset, total=total, next_offset=next_offset)


def normalize_playback(payload: dict[str, Any]) -> PlaybackSnapshot:
    item = payload.get("item") or {}
    shown = shown_fields(item)
    album_art_id = spotify_image_id(shown["album_art_url"])
    device = payload.get("device") or {}
    title = shown["title"]
    if not title and payload.get("is_playing"):
        title = name_in_local_uri(shown["uri"]) or words_without_item(payload.get("currently_playing_type"))
    if is_episode(shown):
        payload = payload | {"item": without_descriptions(item)}

    return PlaybackSnapshot(
        is_playing=bool(payload.get("is_playing")),
        progress_ms=payload.get("progress_ms"),
        item_id=item.get("id"),
        item_uri=shown["uri"],
        item_type=item.get("type"),
        title=title,
        artists=shown["artists"],
        album=shown["album"],
        album_art_url=shown["album_art_url"],
        album_art_id=album_art_id,
        knob_art_version=album_art_id,
        duration_ms=item.get("duration_ms"),
        device_id=device.get("id"),
        device_name=device.get("name"),
        device_type=device.get("type"),
        device_is_active=device.get("is_active"),
        device_volume_percent=device.get("volume_percent"),
        volume_control_supported=bool(device.get("supports_volume")),
        shuffle_state=payload.get("shuffle_state"),
        smart_shuffle=payload["smart_shuffle"] if isinstance(payload.get("smart_shuffle"), bool) else None,
        repeat_state=payload.get("repeat_state"),
        shuffle_locked=locked(payload, "toggling_shuffle"),
        repeat_locked=locked(payload, "toggling_repeat_context", "toggling_repeat_track"),
        raw=payload,
    )


def locked(payload: dict[str, Any], *switches: str) -> bool | None:
    """An advertisement locks everything for half a minute. That says nothing about the music around it."""
    actions = payload.get("actions")
    if not isinstance(actions, dict) or payload.get("currently_playing_type") == "ad":
        return None
    forbidden = actions.get("disallows")
    return isinstance(forbidden, dict) and all(forbidden.get(switch) is True for switch in switches)


def words_without_item(playing_type: Any) -> str:
    """For something that plays and that Spotify does not name. The knob takes an empty title for silence."""
    return {"ad": "Advertisement", "episode": "Podcast", "track": "Unknown song"}.get(playing_type, "Unknown audio")


def name_in_local_uri(uri: str | None) -> str | None:
    """A file of the user can come without a name, but its address has it: spotify:local:artist:album:title:seconds."""
    parts = uri.split(":") if uri else []
    return unquote_plus(parts[4]).strip() or None if len(parts) == 6 and parts[1] == "local" else None


def without_descriptions(episode: dict[str, Any]) -> dict[str, Any]:
    """They can be longer than all the rest of the message."""
    kept = {key: value for key, value in episode.items() if key not in ("description", "html_description")}
    return kept | {"show": without_descriptions(kept["show"])} if isinstance(kept.get("show"), dict) else kept


def spotify_image_id(url: str | None) -> str | None:
    if not url:
        return None
    return url.rstrip("/").split("/")[-1] or None
