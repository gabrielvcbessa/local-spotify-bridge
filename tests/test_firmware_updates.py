import base64
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import knob_state, main, runtime
from app.config import Settings
from app.firmware_updates import FirmwareStore, canonical_manifest


ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "scripts" / "firmware_manifest.py"
BASE = "/v1/firmware/m5-stopwatch"
FIRMWARE = b"\xe9firmware" * 100


def manifest_for(firmware=FIRMWARE, **changes):
    return {
        "schema_version": 1,
        "firmware_version": "2026.07.14-1",
        "build_commit": "abc123",
        "device_model": "m5-stopwatch-esp32s3",
        "min_current_version": "2026.07.01-1",
        "firmware_size": len(firmware),
        "firmware_sha256": hashlib.sha256(firmware).hexdigest(),
        "signature": base64.b64encode(b"s" * 64).decode(),
        **changes,
    }


@pytest.fixture
def package(tmp_path, monkeypatch):
    folder = tmp_path / "firmware"
    folder.mkdir()
    settings = Settings(FIRMWARE_DIR=str(folder), FIRMWARE_MAX_BYTES=4096, _env_file=None)
    monkeypatch.setattr(runtime, "firmware_store", FirmwareStore(settings))

    def write(manifest=None, firmware=FIRMWARE):
        (folder / "manifest.json").write_text(json.dumps(manifest or manifest_for()))
        (folder / "firmware.bin").write_bytes(firmware)
        return folder

    return write


def fetch():
    client = TestClient(main.app)
    return client.get(f"{BASE}/manifest.json"), client.get(f"{BASE}/firmware.bin")


def statuses():
    return tuple(response.status_code for response in fetch())


def test_valid_package_is_served_as_stored(package):
    folder = package()

    manifest, firmware = fetch()

    assert manifest.content == (folder / "manifest.json").read_bytes()
    assert manifest.headers["content-type"] == "application/json"
    assert firmware.content == FIRMWARE
    assert firmware.headers["content-length"] == str(len(FIRMWARE))
    assert "signed_ota" in knob_state.mqtt_knob_config()["protocol"]["features"]


def test_nothing_is_served_without_a_package(package):
    assert statuses() == (404, 404)


def test_default_folder_is_next_to_the_state_file():
    store = FirmwareStore(Settings(DATA_PATH="/data/bridge-state.json", _env_file=None))
    assert store.root == Path("/data/firmware/m5-stopwatch")


@pytest.mark.parametrize(
    "changes",
    [
        {"firmware_sha256": "0" * 64},
        {"firmware_size": 1},
        {"firmware_size": True},
        {"device_model": "other"},
        {"schema_version": 2},
        {"schema_version": True},
        {"firmware_version": "../../etc"},
        {"min_current_version": "2027.01.01-1"},
        {"signature": ""},
        {"signature": "not base64!"},
        {"signature": base64.b64encode(b"short").decode()},
        {"extra": "field"},
    ],
)
def test_wrong_manifest_is_refused(package, changes):
    package(manifest_for(**changes))
    assert statuses() == (409, 409)


def test_mismatch_after_a_good_package_is_noticed(package):
    folder = package()
    assert statuses() == (200, 200)

    (folder / "firmware.bin").write_bytes(FIRMWARE + b"!")
    assert statuses() == (409, 409)

    package()
    assert statuses() == (200, 200)


def test_size_limits(package):
    big = b"x" * 5000
    package(manifest_for(big), big)
    assert statuses() == (409, 409)
    folder = package()
    (folder / "manifest.json").write_text(" " * 20_000)
    assert statuses() == (409, 409)
    (folder / "manifest.json").write_bytes(b"\xff\xfe")
    assert statuses() == (409, 409)


def test_links_are_refused(package, tmp_path):
    secret = tmp_path / "bridge-state.json"
    secret.write_text('{"spotify_refresh_token":"secret"}')
    folder = package()
    (folder / "manifest.json").unlink()
    os.symlink(secret, folder / "manifest.json")

    manifest, _ = fetch()

    assert manifest.status_code == 409
    assert "secret" not in manifest.text


@pytest.mark.parametrize("path", ["..%2f..%2fbridge-state.json", "../../bridge-state.json", "other.bin", ""])
def test_no_other_file_can_be_asked_for(package, path):
    package()
    assert TestClient(main.app).get(f"{BASE}/{path}").status_code == 404


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_hosting_is_read_only(package, method):
    package()
    assert TestClient(main.app).request(method, f"{BASE}/firmware.bin").status_code == 405


def test_canonical_form_is_fixed():
    """The knob has to rebuild exactly these bytes before it checks the signature."""
    assert canonical_manifest(manifest_for(b"abc")) == (
        b'{"build_commit":"abc123","device_model":"m5-stopwatch-esp32s3",'
        b'"firmware_sha256":"ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",'
        b'"firmware_size":3,"firmware_version":"2026.07.14-1",'
        b'"min_current_version":"2026.07.01-1","schema_version":1}'
    )


def require_signing_library():
    if os.environ.get("CI"):
        # A skip would hide that nobody tests the signatures any more.
        import cryptography  # noqa: F401
    else:
        pytest.importorskip("cryptography")


def run_tool(*args):
    return subprocess.run([sys.executable, str(TOOL), *map(str, args)], capture_output=True, text=True, timeout=30)


def test_tool_builds_a_package_that_the_bridge_serves(package, tmp_path):
    require_signing_library()
    folder = package()
    key = tmp_path / "keys" / "signing.pem"
    created = run_tool("keygen", "--private-key", key)
    assert created.returncode == 0, created.stderr
    assert key.stat().st_mode & 0o777 == 0o600
    assert "PRIVATE" not in created.stdout
    public_key = created.stdout.split()[-1]
    assert run_tool("keygen", "--private-key", key).returncode == 1

    source = tmp_path / "build.bin"
    source.write_bytes(FIRMWARE)
    build = ["build", "--firmware", source, "--version", "2026.08.01-1", "--min-version", "2026.07.01-1"]
    build += ["--commit", "abc123", "--output", folder, "--private-key"]
    built = run_tool(*build, key)
    assert built.returncode == 0, built.stderr
    assert statuses() == (200, 200)
    assert run_tool("verify", "--package", folder, "--public-key", public_key).returncode == 0

    other = base64.b64encode(b"\x01" * 32).decode()
    assert run_tool("verify", "--package", folder, "--public-key", other).returncode == 1

    key.chmod(0o644)
    assert "chmod 600" in run_tool(*build, key).stderr


def test_tool_refuses_a_key_inside_a_repository(tmp_path):
    require_signing_library()
    (tmp_path / ".git").mkdir()
    result = run_tool("keygen", "--private-key", tmp_path / "sub" / "key.pem")
    assert result.returncode == 1
    assert "outside git repositories" in result.stderr
    assert not (tmp_path / "sub").exists()
