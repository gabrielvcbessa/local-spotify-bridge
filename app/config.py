from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


REQUIRED_SPOTIFY_FEATURE_SCOPES = ("user-library-read", "user-library-modify")


# Album covers come from i.scdn.co. Playlist covers come from many names below both domains.
DEFAULT_IMAGE_HOSTS = "scdn.co,spotifycdn.com"


class Settings(BaseSettings):
    spotify_client_id: str = Field(default="", alias="SPOTIFY_CLIENT_ID")
    spotify_client_secret: str = Field(default="", alias="SPOTIFY_CLIENT_SECRET")
    spotify_refresh_token: str = Field(default="", alias="SPOTIFY_REFRESH_TOKEN")
    spotify_redirect_uri: str = Field(
        default="http://localhost:8090/v1/auth/callback",
        alias="SPOTIFY_REDIRECT_URI",
    )
    spotify_scopes: str = Field(
        default=(
            "user-read-playback-state user-modify-playback-state "
            "playlist-read-private playlist-read-collaborative "
            "user-library-read user-library-modify"
        ),
        alias="SPOTIFY_SCOPES",
    )
    data_path: str = Field(default="data/bridge-state.json", alias="DATA_PATH")
    public_base_url: str = Field(default="", alias="PUBLIC_BASE_URL")
    bridge_build_commit: str = Field(default="", alias="BRIDGE_BUILD_COMMIT")
    bridge_build_ref: str = Field(default="", alias="BRIDGE_BUILD_REF")
    bridge_build_source: str = Field(default="", alias="BRIDGE_BUILD_SOURCE")
    bridge_profile_id: str = Field(default="default", alias="BRIDGE_PROFILE_ID")
    bridge_profile_name: str = Field(default="Local bridge", alias="BRIDGE_PROFILE_NAME")
    bridge_profile_registry_json: str = Field(default="", alias="BRIDGE_PROFILE_REGISTRY_JSON")
    art_cache_max_age_seconds: int = Field(default=604800, alias="ART_CACHE_MAX_AGE_SECONDS")
    art_cache_max_bytes: int = Field(default=209715200, alias="ART_CACHE_MAX_BYTES")
    art_memory_cache_max_bytes: int = Field(default=33554432, alias="ART_MEMORY_CACHE_MAX_BYTES")
    art_memory_cache_max_age_seconds: int = Field(default=86400, alias="ART_MEMORY_CACHE_MAX_AGE_SECONDS")

    host: str = Field(default="0.0.0.0", alias="HOST")
    port: int = Field(default=8090, alias="PORT")
    image_allowed_hosts: str = Field(default="", alias="IMAGE_ALLOWED_HOSTS")
    bridge_api_key: str = Field(default="", alias="BRIDGE_API_KEY")
    poll_interval_seconds: float = Field(default=5.0, alias="POLL_INTERVAL_SECONDS")
    spotify_quiet_poll_max_interval_seconds: float = Field(
        default=60.0,
        alias="SPOTIFY_QUIET_POLL_MAX_INTERVAL_SECONDS",
    )
    spotify_display_off_poll_interval_seconds: float = Field(
        default=15.0,
        alias="SPOTIFY_DISPLAY_OFF_POLL_INTERVAL_SECONDS",
    )
    spotify_quiet_devices_poll_max_interval_seconds: float = Field(
        default=300.0,
        alias="SPOTIFY_QUIET_DEVICES_POLL_MAX_INTERVAL_SECONDS",
    )
    spotify_idle_poll_interval_seconds: float = Field(default=300.0, alias="SPOTIFY_IDLE_POLL_INTERVAL_SECONDS")
    spotify_background_poll_interval_seconds: float = Field(default=30.0, alias="SPOTIFY_BACKGROUND_POLL_INTERVAL_SECONDS")
    spotify_playlist_poll_interval_seconds: float = Field(default=7200.0, alias="SPOTIFY_PLAYLIST_POLL_INTERVAL_SECONDS")
    active_consumer_ttl_seconds: float = Field(default=120.0, alias="ACTIVE_CONSUMER_TTL_SECONDS")
    spotify_rate_limit_window_seconds: float = Field(default=30.0, alias="SPOTIFY_RATE_LIMIT_WINDOW_SECONDS")
    spotify_rate_limit_soft_requests_per_window: int = Field(
        default=20,
        alias="SPOTIFY_RATE_LIMIT_SOFT_REQUESTS_PER_WINDOW",
    )
    spotify_rate_limit_soft_ratio: float = Field(default=0.8, alias="SPOTIFY_RATE_LIMIT_SOFT_RATIO")
    spotify_rate_limit_backoff_multiplier: float = Field(
        default=1.25,
        alias="SPOTIFY_RATE_LIMIT_BACKOFF_MULTIPLIER",
    )
    spotify_rate_limit_max_poll_interval_seconds: float = Field(
        default=60.0,
        alias="SPOTIFY_RATE_LIMIT_MAX_POLL_INTERVAL_SECONDS",
    )
    spotify_rate_limit_retry_after_padding_seconds: float = Field(
        default=0.5,
        alias="SPOTIFY_RATE_LIMIT_RETRY_AFTER_PADDING_SECONDS",
    )
    spotify_preload_next_enabled: bool = Field(default=True, alias="SPOTIFY_PRELOAD_NEXT_ENABLED")
    spotify_playlist_sort: str = Field(default="spotify", alias="SPOTIFY_PLAYLIST_SORT")
    spotify_track_end_refresh_padding_seconds: float = Field(
        default=1.0,
        alias="SPOTIFY_TRACK_END_REFRESH_PADDING_SECONDS",
    )
    command_followup_refresh_delays_seconds: str = Field(
        default="0.25,0.8",
        alias="COMMAND_FOLLOWUP_REFRESH_DELAYS_SECONDS",
    )
    command_followup_refresh_profiles_seconds: str = Field(
        default=(
            "play=0.2,0.6;"
            "pause=0.2,0.6;"
            "play_pause=0.2,0.6;"
            "next=0.2,0.7,1.5;"
            "previous=0.2,0.7,1.5;"
            "select_source=0.3,0.9,1.8;"
            "play_library_item=0.3,0.9,1.8;"
            "save_current_track=0.2,0.6;"
            "unsave_current_track=0.2,0.6;"
            "transfer=0.3,0.9,1.8;"
            "play_on_device=0.3,0.9,1.8,3.0"
        ),
        alias="COMMAND_FOLLOWUP_REFRESH_PROFILES_SECONDS",
    )
    state_change_progress_drift_ms: int = Field(default=5000, alias="STATE_CHANGE_PROGRESS_DRIFT_MS")
    # Only where something starts the process again after it ended, as Docker does.
    restart_when_unhealthy: bool = Field(default=False, alias="RESTART_WHEN_UNHEALTHY")
    debug_telemetry_max_events: int = Field(default=20000, alias="DEBUG_TELEMETRY_MAX_EVENTS")
    debug_telemetry_retention_seconds: int = Field(default=604800, alias="DEBUG_TELEMETRY_RETENTION_SECONDS")

    # Zero days turns the journal off.
    journal_days: float = Field(default=7.0, alias="JOURNAL_DAYS")
    journal_max_bytes: int = Field(default=150 * 1024 * 1024, alias="JOURNAL_MAX_BYTES")

    mqtt_enabled: bool = Field(default=False, alias="MQTT_ENABLED")
    mqtt_host: str = Field(default="localhost", alias="MQTT_HOST")
    mqtt_port: int = Field(default=1883, alias="MQTT_PORT")
    mqtt_username: str = Field(default="", alias="MQTT_USERNAME")
    mqtt_password: str = Field(default="", alias="MQTT_PASSWORD")
    mqtt_topic_prefix: str = Field(default="local-spotify-bridge", alias="MQTT_TOPIC_PREFIX")
    mqtt_knob_topic_prefix: str = Field(default="rotary", alias="MQTT_KNOB_TOPIC_PREFIX")
    mqtt_knob_device_id: str = Field(default="knob", alias="MQTT_KNOB_DEVICE_ID")
    mqtt_qos: int = Field(default=1, alias="MQTT_QOS")
    mqtt_knob_art_size: int = Field(default=360, alias="MQTT_KNOB_ART_SIZE")
    mqtt_knob_art_swap: str = Field(default="lvgl", alias="MQTT_KNOB_ART_SWAP")
    mqtt_knob_art_variant: str = Field(default="player-bg", alias="MQTT_KNOB_ART_VARIANT")
    mqtt_art_enabled: bool = Field(default=False, alias="MQTT_ART_ENABLED")

    home_assistant_discovery_enabled: bool = Field(default=False, alias="HOME_ASSISTANT_DISCOVERY_ENABLED")
    home_assistant_discovery_prefix: str = Field(
        default="homeassistant",
        alias="HOME_ASSISTANT_DISCOVERY_PREFIX",
    )
    speaker_suggestion_topic: str = Field(default="", alias="SPEAKER_SUGGESTION_TOPIC")
    room_speakers: str = Field(default="", alias="ROOM_SPEAKERS")

    cover_pictures_enabled: bool = Field(default=True, alias="COVER_PICTURES_ENABLED")
    cover_pictures_cache_max_bytes: int = Field(default=100 * 1024 * 1024, alias="COVER_PICTURES_CACHE_MAX_BYTES")
    cover_pictures_timeout_seconds: float = Field(default=15.0, alias="COVER_PICTURES_TIMEOUT_SECONDS")
    bedroom_speakers: str = Field(default="", alias="BEDROOM_SPEAKERS")
    speaker_names: str = Field(default="", alias="SPEAKER_NAMES")
    time_zone: str = Field(default="", alias="TIME_ZONE")

    firmware_dir: str = Field(default="", alias="FIRMWARE_DIR")
    firmware_max_bytes: int = Field(default=8 * 1024 * 1024, alias="FIRMWARE_MAX_BYTES")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    @property
    def spotify_configured(self) -> bool:
        return bool(
            self.spotify_client_id
            and self.spotify_client_secret
            and self.spotify_refresh_token
        )

    @property
    def spotify_auth_configured(self) -> bool:
        return bool(self.spotify_client_id and self.spotify_client_secret)

    @property
    def spotify_scope_list(self) -> list[str]:
        scopes = [scope for scope in self.spotify_scopes.split() if scope]
        for scope in REQUIRED_SPOTIFY_FEATURE_SCOPES:
            if scope not in scopes:
                scopes.append(scope)
        return scopes

    @property
    def command_followup_refresh_delays(self) -> tuple[float, ...]:
        return self._parse_delays(self.command_followup_refresh_delays_seconds)

    @property
    def command_followup_refresh_profiles(self) -> dict[str, tuple[float, ...]]:
        profiles: dict[str, tuple[float, ...]] = {}
        for raw_profile in self.command_followup_refresh_profiles_seconds.split(";"):
            raw_profile = raw_profile.strip()
            if not raw_profile or "=" not in raw_profile:
                continue
            command, raw_delays = raw_profile.split("=", 1)
            command = command.strip()
            if command:
                profiles[command] = self._parse_delays(raw_delays)
        return profiles

    @property
    def image_allowed_host_list(self) -> list[str]:
        """Hosts for images. Each entry also allows the names below it."""
        hosts = (host.strip().strip(".").casefold() for host in self.image_allowed_hosts.split(","))
        return [host for host in hosts if host] or DEFAULT_IMAGE_HOSTS.split(",")

    @property
    def play_on_device_refresh_delays(self) -> tuple[float, ...]:
        """Checkpoints for a combined start; an idle speaker answers slower than an active one.

        The knob stops waiting for a command result after 5 s, so the last checkpoint stays below that.
        """
        return self.command_followup_refresh_profiles.get("play_on_device") or (0.3, 0.9, 1.8, 3.0)

    @property
    def effective_speaker_suggestion_topic(self) -> str:
        return self.speaker_suggestion_topic.strip("/ ") or f"{self.mqtt_topic_prefix.strip('/')}/suggested_speaker"

    @property
    def room_speaker_map(self) -> dict[str, str]:
        return self._parse_names(self.room_speakers)

    @property
    def speaker_name_map(self) -> dict[str, str]:
        """The name to show, by device id or real name."""
        return self._parse_names(self.speaker_names)

    def is_bedroom(self, device_id: str | None, device_name: str | None) -> bool:
        """Whether BEDROOM_SPEAKERS names this speaker, by id or by name."""
        rooms = {entry.strip().casefold() for entry in self.bedroom_speakers.split(";")} - {""}
        return any(value and value.strip().casefold() in rooms for value in (device_id, device_name))

    def command_followup_refresh_delays_for(self, command_type: str) -> tuple[float, ...]:
        return self.command_followup_refresh_profiles.get(command_type, self.command_followup_refresh_delays)

    @staticmethod
    def _parse_names(value: str) -> dict[str, str]:
        names: dict[str, str] = {}
        for entry in value.split(";"):
            key, _, name = entry.partition("=")
            if key.strip() and name.strip():
                names[key.strip().casefold()] = name.strip()
        return names

    @staticmethod
    def _parse_delays(value: str) -> tuple[float, ...]:
        delays: list[float] = []
        for raw_delay in value.split(","):
            raw_delay = raw_delay.strip()
            if not raw_delay:
                continue
            try:
                delay = float(raw_delay)
            except ValueError:
                continue
            if delay > 0:
                delays.append(delay)
        return tuple(delays)


@lru_cache
def get_settings() -> Settings:
    return Settings()
