"""Access key for everything that changes something, and the state value of the Spotify login.

Read-only endpoints stay open on purpose: the knob fetches artwork and the deployment verifier reads
/health and /v1/knob/config without credentials.
"""

import asyncio
import hashlib
import hmac
import logging
import secrets
import time
from collections import OrderedDict
from urllib.parse import parse_qs, urlsplit

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .config import Settings, get_settings


logger = logging.getLogger(__name__)

API_KEY_HEADER = "X-API-Key"
SESSION_COOKIE = "bridge_session"
SESSION_SECONDS = 12 * 3600
MAX_LOGIN_BODY_BYTES = 4096
FAILED_LOGIN_DELAY_SECONDS = 0.5
# Names instead of addresses in the form, so that it cannot be used to send people elsewhere.
LOGIN_DESTINATIONS = {"debug": "/debug", "spotify": "/v1/auth/login"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def configured_api_key(settings: Settings | None = None) -> str:
    return (settings or get_settings()).bridge_api_key.strip()


def warn_if_open(settings: Settings) -> None:
    if not configured_api_key(settings):
        logger.warning(
            "BRIDGE_API_KEY is not set: everyone on this network can control playback and open the debug pages."
        )


def key_matches(candidate: str, expected: str) -> bool:
    # Hashing first gives both sides the same length, so the comparison time says nothing about it.
    return hmac.compare_digest(
        hashlib.sha256(candidate.encode()).digest(), hashlib.sha256(expected.encode()).digest()
    )


def create_session(api_key: str, *, now: float | None = None) -> str:
    expires_at = int((time.time() if now is None else now) + SESSION_SECONDS)
    return f"{expires_at}.{_session_signature(api_key, expires_at)}"


def session_is_valid(value: str, api_key: str, *, now: float | None = None) -> bool:
    expires_text, _, signature = value.partition(".")
    if not (expires_text.isascii() and expires_text.isdigit()) or len(expires_text) > 12:
        return False
    if int(expires_text) < (time.time() if now is None else now):
        return False
    return hmac.compare_digest(
        signature.encode(), _session_signature(api_key, int(expires_text)).encode()
    )


def _session_signature(api_key: str, expires_at: int) -> str:
    return hmac.new(api_key.encode(), f"bridge-session:{expires_at}".encode(), hashlib.sha256).hexdigest()


def _header_key(request: Request) -> str:
    direct = request.headers.get(API_KEY_HEADER, "")
    if direct:
        return direct
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    return token.strip() if scheme.casefold() == "bearer" else ""


def _same_origin(request: Request) -> bool:
    origin = request.headers.get("origin", "")
    return bool(origin) and urlsplit(origin).netloc == request.headers.get("host", "")


def is_authorized(request: Request) -> bool:
    api_key = configured_api_key()
    if not api_key:
        return True
    header_key = _header_key(request)
    if header_key:
        return key_matches(header_key, api_key)
    session = request.cookies.get(SESSION_COOKIE, "")
    if not session or not session_is_valid(session, api_key):
        return False
    # SameSite treats every port of this host as the same site, so check the origin as well.
    return request.method in SAFE_METHODS or _same_origin(request)


async def require_api_key(request: Request) -> None:
    if not is_authorized(request):
        raise HTTPException(
            status_code=401,
            detail=f"This request needs the bridge access key in the {API_KEY_HEADER} header.",
            headers={"WWW-Authenticate": "Bearer"},
        )


def login_page(*, destination: str = "debug", failed: bool = False) -> HTMLResponse:
    """Ask for the key, then continue to one of the fixed LOGIN_DESTINATIONS."""
    message = '<p class="error" role="alert">That key is not correct.</p>' if failed else ""
    return HTMLResponse(
        f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Local Spotify Bridge</title>
  <style>
    :root {{ color-scheme: dark; font-family: system-ui, sans-serif; background: #101418; color: #e7ecef; }}
    form {{ max-width: 320px; margin: 18vh auto 0; padding: 0 16px; display: grid; gap: 12px; }}
    h1 {{ font-size: 20px; margin: 0; }}
    input, button {{ font: inherit; padding: 10px; border-radius: 6px; border: 1px solid #354652; }}
    input {{ background: #161d23; color: inherit; }}
    button {{ background: #2b6f61; color: inherit; cursor: pointer; }}
    .error {{ color: #ff8b8b; margin: 0; }}
  </style>
</head>
<body>
  <form method="post" action="/debug/login">
    <h1>Local Spotify Bridge</h1>
    {message}
    <input type="hidden" name="destination" value="{destination}">
    <label for="key">Access key</label>
    <input id="key" name="key" type="password" autocomplete="current-password" required autofocus>
    <button>Continue</button>
  </form>
</body>
</html>""",
        status_code=401,
        headers={"Cache-Control": "no-store"},
    )


async def login(request: Request) -> Response:
    api_key = configured_api_key()
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_LOGIN_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Login form is too large.")
    form = parse_qs(body.decode("utf-8", errors="replace"))
    destination = form.get("destination", [""])[0]
    if destination not in LOGIN_DESTINATIONS:
        destination = "debug"
    response = RedirectResponse(LOGIN_DESTINATIONS[destination], status_code=303)
    if not api_key:
        return response
    if not key_matches(form.get("key", [""])[0].strip(), api_key):
        await asyncio.sleep(FAILED_LOGIN_DELAY_SECONDS)
        return login_page(destination=destination, failed=True)
    response.set_cookie(
        SESSION_COOKIE,
        create_session(api_key),
        max_age=SESSION_SECONDS,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
    )
    return response


class OAuthStates:
    """One-time values that tie a Spotify callback to a login that this bridge started."""

    def __init__(self, *, ttl_seconds: float = 900, max_entries: int = 256) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._issued: OrderedDict[str, float] = OrderedDict()

    def issue(self) -> str:
        state = secrets.token_urlsafe(32)
        self._issued[state] = time.monotonic() + self._ttl_seconds
        while len(self._issued) > self._max_entries:
            self._issued.popitem(last=False)
        return state

    def consume(self, state: str | None) -> bool:
        expires_at = self._issued.pop(state, None) if state else None
        return expires_at is not None and expires_at >= time.monotonic()


oauth_states = OAuthStates()


async def require_oauth_state(state: str | None = None) -> None:
    if not oauth_states.consume(state):
        raise HTTPException(
            status_code=400,
            detail="This Spotify login was not started here, or it expired. Start again from /v1/auth/login.",
        )
