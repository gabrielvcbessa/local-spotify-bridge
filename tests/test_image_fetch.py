from io import BytesIO

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import image_fetch, main, runtime
from app.config import Settings
from app.image_fetch import ImageNotAllowed, ImageUnavailable, check_image_url
from app.spotify import SpotifyClient
from app.store import RuntimeStore


HOSTS = Settings(_env_file=None).image_allowed_host_list
COVER = "https://i.scdn.co/image/abc"


def picture(size=(8, 8), format="PNG"):
    output = BytesIO()
    Image.new("1", size).save(output, format=format)
    return output.getvalue()


def client_with(handler, tmp_path, **settings):
    settings = Settings(DATA_PATH=str(tmp_path / "s.json"), _env_file=None, **settings)
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return SpotifyClient(settings, RuntimeStore(settings), http)


@pytest.mark.parametrize(
    "url",
    [
        COVER,
        "https://i.scdn.co:443/image/abc",
        "https://mosaic.scdn.co/640/abc",
        "https://image-cdn-ak.spotifycdn.com/image/abc",
        "https://I.SCDN.CO/image/abc",
    ],
)
def test_spotify_image_hosts_are_allowed(url):
    check_image_url(url, HOSTS)


@pytest.mark.parametrize(
    "url",
    [
        "http://i.scdn.co/image/abc",
        "https://i.scdn.co:8443/image/abc",
        "https://user@i.scdn.co/image/abc",
        "https://i.scdn.co@127.0.0.1/image",
        "https://127.0.0.1/",
        "https://[::1]/",
        "https://router.lan/admin.json",
        "https://evilscdn.co/image",
        "https://scdn.co.evil.example/image",
        "https://i.scdn.co\\@evil.example/",
        "file:///etc/passwd",
        "//i.scdn.co/image",
        "https://",
        "",
        "not a url",
        "https://i.scdn.co:port/",
    ],
)
def test_everything_else_is_refused(url):
    with pytest.raises(ImageNotAllowed):
        check_image_url(url, HOSTS)


def test_host_list_is_a_setting():
    custom = Settings(IMAGE_ALLOWED_HOSTS=" Images.Example. ,,", _env_file=None)
    assert custom.image_allowed_host_list == ["images.example"]
    assert Settings(IMAGE_ALLOWED_HOSTS=" , ", _env_file=None).image_allowed_host_list == HOSTS


@pytest.mark.asyncio
async def test_redirects_are_followed_only_to_allowed_hosts(tmp_path):
    asked = []
    target = "https://mosaic.scdn.co/ok"

    def handler(request):
        asked.append(str(request.url))
        if request.url.path == "/ok":
            return httpx.Response(200, content=picture())
        return httpx.Response(302, headers={"location": target})

    client = client_with(handler, tmp_path)
    assert await client.fetch_image(COVER) == picture()

    for target in ("http://i.scdn.co/ok", "https://169.254.169.254/ok", "//router.lan/ok"):
        asked.clear()
        with pytest.raises(ImageNotAllowed):
            await client.fetch_image(COVER)
        assert asked == [COVER]

    target = COVER
    asked.clear()
    with pytest.raises(ImageUnavailable):
        await client.fetch_image(COVER)
    assert len(asked) == image_fetch.MAX_REDIRECTS + 1


@pytest.mark.asyncio
async def test_size_is_limited_while_loading(tmp_path, monkeypatch):
    monkeypatch.setattr(image_fetch, "MAX_IMAGE_BYTES", 1000)
    sent = []

    async def endless():
        while True:
            sent.append(1)
            yield b"x" * 100

    client = client_with(lambda _: httpx.Response(200, content=endless()), tmp_path)
    with pytest.raises(ImageUnavailable):
        await client.fetch_image(COVER)
    assert len(sent) == 11


@pytest.mark.asyncio
async def test_a_small_file_with_a_huge_picture_is_refused(tmp_path):
    huge = picture((6000, 6000))
    assert len(huge) < 100_000
    client = client_with(lambda _: httpx.Response(200, content=huge), tmp_path)
    with pytest.raises(ImageUnavailable):
        await client.fetch_image(COVER)


@pytest.fixture
def proxy(tmp_path):
    def use(handler):
        main.app.dependency_overrides[runtime.spotify_client] = lambda: client_with(handler, tmp_path)
        return TestClient(main.app, raise_server_exceptions=False)

    yield use
    main.app.dependency_overrides.clear()


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        (httpx.Response(403, json={"internal": "secret detail"}), 502),
        (httpx.Response(404, json={"internal": "secret detail"}), 404),
        (httpx.Response(200, json={"internal": "secret detail"}), 502),
    ],
)
def test_upstream_content_is_never_returned(proxy, answer, status):
    client = proxy(lambda _: answer)
    for path in (f"/v1/art/proxy.jpg?url={COVER}", "/v1/art/not-cached-image.rgb565"):
        response = client.get(path)
        assert response.status_code == status
        assert "secret" not in response.text
        assert response.json() == {"detail": "The image could not be loaded."}


def test_proxy_refuses_other_hosts_without_asking_them(proxy):
    def handler(request):
        raise AssertionError(request.url)

    response = proxy(handler).get("/v1/art/proxy.jpg", params={"url": "http://router.lan/admin.json"})
    assert response.status_code == 400


def test_proxy_still_serves_covers(proxy):
    response = proxy(lambda _: httpx.Response(200, content=picture((64, 64)))).get(
        "/v1/art/proxy.jpg", params={"url": COVER, "size": 32}
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"


def test_unreachable_host_gives_a_plain_error(proxy):
    def handler(_):
        raise httpx.ConnectError("no route to 10.0.0.1")

    response = proxy(handler).get("/v1/art/proxy.jpg", params={"url": COVER})
    assert response.status_code == 502
    assert "10.0.0.1" not in response.text
