"""Stable, short error codes shared with the knob.

The knob maps these codes to its own short text, so the values are part of the MQTT contract:
``spotify_busy``, ``device_gone``, ``not_connected``, ``needs_login``, ``not_allowed``, ``failed``.
Malformed commands keep the older ``invalid_payload`` code, which only a broken client can cause.
"""

import json
from typing import Any

import httpx

from .spotify import SpotifyAuthNotConfigured, SpotifyNotConfigured, SpotifyPaused


SPOTIFY_BUSY = "spotify_busy"
DEVICE_GONE = "device_gone"
NOT_CONNECTED = "not_connected"
NEEDS_LOGIN = "needs_login"
NOT_ALLOWED = "not_allowed"
FAILED = "failed"
INVALID_PAYLOAD = "invalid_payload"

STABLE_ERROR_CODES = (SPOTIFY_BUSY, DEVICE_GONE, NOT_CONNECTED, NEEDS_LOGIN, NOT_ALLOWED, FAILED)

# Most telling risk first: a restricted speaker is usually reported as inactive too.
_CODES_BY_RISK = (
    ("target_not_found", DEVICE_GONE),
    ("missing_device_id", DEVICE_GONE),
    ("restricted_device", NOT_ALLOWED),
    ("inactive_device", DEVICE_GONE),
    ("volume_unavailable", NOT_ALLOWED),
    ("zero_volume", NOT_ALLOWED),
)


class DeviceNotSafeForControl(ValueError):
    """A device was named explicitly, but Spotify does not list it as usable."""

    def __init__(self, action: str, risks: list[str]) -> None:
        super().__init__(f"{action} target is not safe for live control: {','.join(risks)}")
        self.readiness = {"risks": risks}


class CommandRefused(RuntimeError):
    """The bridge itself does not carry out a command, for a reason that the listener should know."""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


class StartOutcomeUnclear(RuntimeError):
    """A start failed in a way the listener should know more about. The cause decides the code."""


def error_code_for_risks(risks: Any) -> str:
    found = set(risks) if isinstance(risks, list) else set()
    return next((code for risk, code in _CODES_BY_RISK if risk in found), FAILED)


def error_code_for_exception(exc: BaseException) -> str:
    if isinstance(exc, StartOutcomeUnclear) and exc.__cause__ is not None:
        return error_code_for_exception(exc.__cause__)
    if isinstance(exc, CommandRefused):
        return exc.code
    readiness = getattr(exc, "readiness", None)
    if isinstance(readiness, dict):
        return error_code_for_risks(readiness.get("risks"))
    if isinstance(exc, (SpotifyNotConfigured, SpotifyAuthNotConfigured)):
        return NEEDS_LOGIN
    if isinstance(exc, SpotifyPaused):
        return SPOTIFY_BUSY
    if isinstance(exc, httpx.HTTPStatusError):
        return _error_code_for_response(exc.response)
    if isinstance(exc, httpx.TransportError):
        return NOT_CONNECTED
    if isinstance(exc, TimeoutError):
        # Our own time limit; usually a wait that Spotify asked for.
        return SPOTIFY_BUSY
    # A Spotify answer can be wrong JSON; that is not the client's fault.
    if isinstance(exc, (json.JSONDecodeError, ValueError, TypeError)):
        return INVALID_PAYLOAD
    return FAILED


def _error_code_for_response(response: httpx.Response) -> str:
    status = response.status_code
    if status == 429 or status >= 500:
        return SPOTIFY_BUSY
    if status == 401:
        return NEEDS_LOGIN
    try:
        url = response.request.url
    except RuntimeError:
        url = None
    if url is not None and url.host == "accounts.spotify.com":
        # The token endpoint answers 400 invalid_grant when the login was revoked.
        return NEEDS_LOGIN
    if status == 403:
        return NOT_ALLOWED
    if status == 404 and url is not None and "/me/player" in url.path:
        return DEVICE_GONE if blames_device(response) else FAILED
    return FAILED


def blames_device(response: httpx.Response) -> bool:
    """Whether a refused player request is about the speaker.

    Spotify also answers 404 for a playlist it cannot play, so the speaker counts only when the body
    names it or says nothing at all.
    """
    body = response.text.casefold()
    return response.status_code == 404 and (not body.strip() or "device" in body)


def error_envelope(code: str, message: str, *, error_type: str, source: str) -> dict[str, Any]:
    return {"code": code, "type": error_type, "message": message, "source": source}


def exception_envelope(exc: BaseException, *, source: str) -> dict[str, Any]:
    return error_envelope(
        error_code_for_exception(exc), str(exc), error_type=type(exc).__name__, source=source
    )
