import re
from pathlib import Path

from app.config import Settings


ROOT = Path(__file__).resolve().parents[1]


def test_env_example_lists_known_settings_and_loads():
    text = (ROOT / ".env.example").read_text()
    documented = set(re.findall(r"^([A-Z_]+)=", text, re.M))
    known = {str(field.validation_alias or name).upper() for name, field in Settings.model_fields.items()}

    assert documented - known <= {"HOST", "PORT"}
    for name in (
        "BRIDGE_API_KEY",
        "IMAGE_ALLOWED_HOSTS",
        "MQTT_ART_ENABLED",
        "HOME_ASSISTANT_DISCOVERY_ENABLED",
        "HOME_ASSISTANT_DISCOVERY_PREFIX",
        "SPEAKER_SUGGESTION_TOPIC",
        "ROOM_SPEAKERS",
        "FIRMWARE_DIR",
        "BEDROOM_SPEAKERS",
        "SPEAKER_NAMES",
        "TIME_ZONE",
        "COVER_PICTURES_ENABLED",
        "COVER_PICTURES_CACHE_MAX_BYTES",
        "COVER_PICTURES_TIMEOUT_SECONDS",
        "FIRMWARE_MAX_BYTES",
        "SPOTIFY_QUIET_POLL_MAX_INTERVAL_SECONDS",
        "SPOTIFY_DISPLAY_OFF_POLL_INTERVAL_SECONDS",
        "SPOTIFY_QUIET_DEVICES_POLL_MAX_INTERVAL_SECONDS",
    ):
        assert name in documented
    settings = Settings(_env_file=ROOT / ".env.example")
    assert settings.poll_interval_seconds == 5


def test_repository_holds_no_private_addresses_or_home_folders():
    pattern = re.compile(r"\b(?:192\.168|10\.\d+)\.\d+\.\d+\b|/Users/|/private/tmp")
    files = [path for name in ("app", "docker", "scripts", ".github") for path in (ROOT / name).rglob("*") if path.suffix in {".py", ".sh", ".yml"}]
    files += [ROOT / name for name in ("README.md", "AGENTS.md", ".env.example", "docker-compose.yml", "requirements.lock", "requirements-dev.lock")]
    assert [str(path) for path in files if pattern.search(path.read_text())] == []
