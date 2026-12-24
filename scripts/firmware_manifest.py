#!/usr/bin/env python3
"""Build, sign and check a knob firmware package.

  firmware_manifest.py keygen --private-key ~/keys/knob-firmware.pem
  firmware_manifest.py build  --firmware firmware.bin --version 2026.07.14-1 \\
      --min-version 2026.07.01-1 --commit <sha> --private-key ~/keys/knob-firmware.pem --output out/
  firmware_manifest.py verify --package out/ --public-key <base64 public key>

The private key must live outside every git repository. The bridge and the knob never need it.
Needs the "firmware" extra: pip install -e ".[firmware]"
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.firmware_updates import (  # noqa: E402
    DEVICE_MODEL,
    FIRMWARE_NAME,
    MANIFEST_NAME,
    MANIFEST_SCHEMA_VERSION,
    FirmwareNotAvailable,
    FirmwareRejected,
    FirmwareStore,
    canonical_manifest,
    validate_manifest,
)
from app.config import Settings  # noqa: E402


class ToolError(RuntimeError):
    pass


def private_key_path(value: str) -> Path:
    path = Path(value).expanduser().resolve()
    for folder in path.parents:
        if (folder / ".git").exists():
            raise ToolError(f"Keep the private key outside git repositories; {folder} is one.")
    return path


def keygen(args: argparse.Namespace) -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    path = private_key_path(args.private_key)
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # O_EXCL: losing an old key would lock existing knobs out of updates.
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as file:
        file.write(pem)
    print(f"private key: {path}")
    print(f"public key (base64, for the firmware): {public_key_text(key)}")


def public_key_text(key) -> str:
    return base64.b64encode(key.public_key().public_bytes_raw()).decode("ascii")


def load_private_key(value: str):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    path = private_key_path(value)
    if path.stat().st_mode & 0o077:
        raise ToolError(f"Other users can read {path}. Run: chmod 600 {path}")
    key = load_pem_private_key(path.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ToolError("The private key is not an ed25519 key.")
    return key


def build(args: argparse.Namespace) -> None:
    key = load_private_key(args.private_key)
    firmware = Path(args.firmware).read_bytes()
    limit = Settings.model_fields["firmware_max_bytes"].default
    if not firmware or len(firmware) > limit:
        raise ToolError(f"The firmware must have between 1 and {limit} bytes, not {len(firmware)}.")
    manifest = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "firmware_version": args.version,
        "build_commit": args.commit,
        "device_model": DEVICE_MODEL,
        "min_current_version": args.min_version,
        "firmware_size": len(firmware),
        "firmware_sha256": hashlib.sha256(firmware).hexdigest(),
    }
    manifest["signature"] = base64.b64encode(key.sign(canonical_manifest(manifest))).decode("ascii")
    validate_manifest(manifest)

    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    # The manifest goes last: until then the bridge sees a mismatch and refuses to serve.
    replace_file(output / FIRMWARE_NAME, firmware)
    replace_file(output / MANIFEST_NAME, (json.dumps(manifest, indent=2) + "\n").encode("ascii"))
    print(f"package: {output.resolve()}")
    print(f"version: {args.version}  size: {len(firmware)}  sha256: {manifest['firmware_sha256']}")
    print(f"public key (base64): {public_key_text(key)}")


def replace_file(path: Path, payload: bytes) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_bytes(payload)
    temporary.chmod(0o644)
    temporary.replace(path)


def verify(args: argparse.Namespace) -> None:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    package = FirmwareStore(Settings(FIRMWARE_DIR=str(Path(args.package).resolve()), _env_file=None)).package()
    manifest = json.loads(package.manifest)
    public_key = Ed25519PublicKey.from_public_bytes(base64.b64decode(args.public_key, validate=True))
    try:
        public_key.verify(base64.b64decode(manifest["signature"]), canonical_manifest(manifest))
    except InvalidSignature:
        raise ToolError("The signature does not belong to this manifest and public key.") from None
    print(f"valid: {package.version}  sha256: {package.sha256}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    command = commands.add_parser("keygen", help="create a signing key")
    command.add_argument("--private-key", required=True)
    command.set_defaults(run=keygen)

    command = commands.add_parser("build", help="build and sign a package")
    command.add_argument("--firmware", required=True)
    command.add_argument("--version", required=True, help="YYYY.MM.DD-N")
    command.add_argument("--min-version", required=True, help="oldest version that may install this one")
    command.add_argument("--commit", required=True, help="firmware commit")
    command.add_argument("--private-key", required=True)
    command.add_argument("--output", required=True)
    command.set_defaults(run=build)

    command = commands.add_parser("verify", help="check a package and its signature")
    command.add_argument("--package", required=True)
    command.add_argument("--public-key", required=True, help="base64")
    command.set_defaults(run=verify)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        args.run(args)
    except ImportError:
        print('error: install the signing library first: pip install -e ".[firmware]"', file=sys.stderr)
        return 1
    except (ToolError, FirmwareNotAvailable, FirmwareRejected, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
