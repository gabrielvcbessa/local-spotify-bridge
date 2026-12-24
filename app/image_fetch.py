"""Loads cover images, and only cover images, from outside.

Image addresses can come from a caller of the art proxy, so they must never reach another machine on
the local network, and an upstream answer that is not an image must never be handed back.
"""

import asyncio
from io import BytesIO

import httpx
from PIL import Image


MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_PIXELS = 25_000_000
MAX_REDIRECTS = 3
TOTAL_TIMEOUT_SECONDS = 20
IMAGE_FORMATS = ("JPEG", "PNG", "WEBP", "GIF")


class ImageNotAllowed(ValueError):
    """The address is not one the bridge may load."""


class ImageUnavailable(RuntimeError):
    """The image could not be loaded. The message never contains upstream content."""

    def __init__(self, status_code: int | None = None) -> None:
        super().__init__("The image could not be loaded.")
        self.status_code = status_code


def check_image_url(url: str | httpx.URL, allowed_hosts: list[str]) -> httpx.URL:
    try:
        parsed = httpx.URL(url)
    except (httpx.InvalidURL, TypeError, ValueError):
        raise ImageNotAllowed("The image address is not valid.") from None
    if parsed.scheme != "https" or parsed.port not in (None, 443) or parsed.userinfo:
        raise ImageNotAllowed("Images are only loaded over plain https addresses.")
    host = parsed.host.rstrip(".").casefold()
    if not any(host == allowed or host.endswith(f".{allowed}") for allowed in allowed_hosts):
        raise ImageNotAllowed("Images are only loaded from the hosts in IMAGE_ALLOWED_HOSTS.")
    return parsed


async def fetch_image(http: httpx.AsyncClient, url: str, allowed_hosts: list[str]) -> bytes:
    try:
        async with asyncio.timeout(TOTAL_TIMEOUT_SECONDS):
            payload = await _download(http, check_image_url(url, allowed_hosts), allowed_hosts)
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError):
        raise ImageUnavailable() from None
    _check_image(payload)
    return payload


async def _download(http: httpx.AsyncClient, url: httpx.URL, allowed_hosts: list[str]) -> bytes:
    for _ in range(MAX_REDIRECTS + 1):
        async with http.stream("GET", url, follow_redirects=False) as response:
            if response.has_redirect_location:
                # Every hop has to pass the same check, or an open redirect would lead anywhere.
                url = check_image_url(url.join(response.headers["location"]), allowed_hosts)
                continue
            if response.status_code != 200:
                raise ImageUnavailable(response.status_code)
            payload = bytearray()
            async for chunk in response.aiter_bytes():
                payload += chunk
                if len(payload) > MAX_IMAGE_BYTES:
                    raise ImageUnavailable()
            return bytes(payload)
    raise ImageUnavailable()


def _check_image(payload: bytes) -> None:
    """Read only the header: a small file can claim a size that would fill the memory."""
    try:
        with Image.open(BytesIO(payload), formats=IMAGE_FORMATS) as image:
            too_large = image.width * image.height > MAX_IMAGE_PIXELS
    except Exception:
        raise ImageUnavailable() from None
    if too_large:
        raise ImageUnavailable()
