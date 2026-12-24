"""Read-only hosting of one signed knob firmware package.

The bridge only stores and hands out the package. It holds no key: the knob verifies the signature
itself. The checks here stop a half-copied or mixed-up package from ever reaching the knob.
The manifest contract is described in the firmware repository (m5-signed-ota-contract.md).
"""

import base64
import binascii
import hashlib
import json
import logging
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any

from .config import Settings


logger = logging.getLogger(__name__)

MANIFEST_NAME = "manifest.json"
FIRMWARE_NAME = "firmware.bin"
MANIFEST_SCHEMA_VERSION = 1
DEVICE_MODEL = "m5-stopwatch-esp32s3"
MAX_MANIFEST_BYTES = 16 * 1024
MANIFEST_FIELDS = (
    "schema_version",
    "firmware_version",
    "build_commit",
    "device_model",
    "min_current_version",
    "firmware_size",
    "firmware_sha256",
    "signature",
)
VERSION_PATTERN = re.compile(r"\d{4}\.\d{2}\.\d{2}-\d{1,4}")
COMMIT_PATTERN = re.compile(r"[0-9A-Za-z._-]{1,64}")
SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")


class FirmwareNotAvailable(RuntimeError):
    """No package has been placed in the folder."""


class FirmwareRejected(RuntimeError):
    """A package exists but must not be served."""


@dataclass(frozen=True)
class FirmwarePackage:
    manifest: bytes
    firmware: bytes
    sha256: str
    version: str


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.split(r"[.-]", version))


def canonical_manifest(manifest: dict[str, Any]) -> bytes:
    """The exact bytes that are signed: every field but the signature, keys sorted, no spaces."""
    unsigned = {key: value for key, value in manifest.items() if key != "signature"}
    return json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def validate_manifest(manifest: Any) -> dict[str, Any]:
    if not isinstance(manifest, dict):
        raise FirmwareRejected("The manifest is not a JSON object.")
    if set(manifest) != set(MANIFEST_FIELDS):
        raise FirmwareRejected("The manifest fields do not match the contract.")
    if type(manifest["schema_version"]) is not int or manifest["schema_version"] != MANIFEST_SCHEMA_VERSION:
        raise FirmwareRejected("The manifest schema version is not supported.")
    if manifest["device_model"] != DEVICE_MODEL:
        raise FirmwareRejected("The manifest is for another device model.")
    for field, pattern in (
        ("firmware_version", VERSION_PATTERN),
        ("min_current_version", VERSION_PATTERN),
        ("build_commit", COMMIT_PATTERN),
        ("firmware_sha256", SHA256_PATTERN),
    ):
        if not isinstance(manifest[field], str) or not pattern.fullmatch(manifest[field]):
            raise FirmwareRejected(f"The manifest field {field} is malformed.")
    if type(manifest["firmware_size"]) is not int or manifest["firmware_size"] <= 0:
        raise FirmwareRejected("The manifest field firmware_size is malformed.")
    if version_key(manifest["min_current_version"]) > version_key(manifest["firmware_version"]):
        raise FirmwareRejected("min_current_version is newer than firmware_version.")
    signature = manifest["signature"]
    try:
        signature_size = len(base64.b64decode(signature, validate=True)) if isinstance(signature, str) else 0
    except (binascii.Error, ValueError):
        signature_size = 0
    if signature_size != 64:
        raise FirmwareRejected("The manifest signature is not an ed25519 signature.")
    return manifest


class FirmwareStore:
    def __init__(self, settings: Settings) -> None:
        self._root = (
            Path(settings.firmware_dir)
            if settings.firmware_dir.strip()
            else Path(settings.data_path).parent / "firmware" / "m5-stopwatch"
        )
        self._max_bytes = settings.firmware_max_bytes
        self._lock = Lock()
        self._stamp: tuple[Any, ...] | None = None
        self._package: FirmwarePackage | None = None

    @property
    def root(self) -> Path:
        return self._root

    def package(self) -> FirmwarePackage:
        """Load and check the package. It blocks, so call it from a worker thread."""
        with self._lock:
            stamp = (self._file_stamp(MANIFEST_NAME), self._file_stamp(FIRMWARE_NAME))
            if self._package is None or stamp != self._stamp:
                self._package = None
                self._package = self._load()
                self._stamp = stamp
            return self._package

    def _file_stamp(self, name: str) -> tuple[int, ...]:
        path = self._root / name
        try:
            info = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            raise FirmwareNotAvailable("No firmware package is available.") from None
        except OSError as exc:
            raise FirmwareRejected(f"{name} cannot be read.") from exc
        if not stat.S_ISREG(info.st_mode):
            # A link could point at anything the bridge can read, including its token store.
            raise FirmwareRejected(f"{name} is not a regular file.")
        return (info.st_ino, info.st_size, info.st_mtime_ns)

    def _read(self, name: str, limit: int) -> bytes:
        try:
            with (self._root / name).open("rb") as file:
                payload = file.read(limit + 1)
        except OSError as exc:
            raise FirmwareRejected(f"{name} cannot be read.") from exc
        if len(payload) > limit:
            raise FirmwareRejected(f"{name} is larger than {limit} bytes.")
        return payload

    def _load(self) -> FirmwarePackage:
        manifest_bytes = self._read(MANIFEST_NAME, MAX_MANIFEST_BYTES)
        try:
            manifest = validate_manifest(json.loads(manifest_bytes))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FirmwareRejected("The manifest is not valid JSON.") from exc
        firmware = self._read(FIRMWARE_NAME, self._max_bytes)
        if len(firmware) != manifest["firmware_size"]:
            raise FirmwareRejected("firmware.bin does not have the size from the manifest.")
        digest = hashlib.sha256(firmware).hexdigest()
        if digest != manifest["firmware_sha256"]:
            raise FirmwareRejected("firmware.bin does not have the SHA-256 from the manifest.")
        return FirmwarePackage(manifest_bytes, firmware, digest, manifest["firmware_version"])
