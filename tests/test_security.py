import importlib
import logging
import re
import time
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app import command_flow, main, runtime
from app import security
from app.config import Settings
from app.models import PlaybackSnapshot


KEY = "correct horse battery staple"

PROTECTED = [
    ("POST", "/v1/control/play"),
    ("POST", "/v1/control/pause"),
    ("POST", "/v1/control/next"),
    ("POST", "/v1/control/previous"),
    ("POST", "/v1/control/transfer"),
    ("POST", "/v1/control/seek"),
    ("POST", "/v1/control/volume"),
    ("POST", "/v1/target"),
    ("POST", "/v1/knob/request"),
    ("POST", "/v1/knob/command"),
    ("DELETE", "/v1/auth/token"),
    ("GET", "/v1/debug/requests"),
    ("GET", "/v1/debug/events"),
    ("GET", "/v1/debug/status"),
]


@pytest.fixture
def keyed(monkeypatch):
    monkeypatch.setattr(runtime.settings, "bridge_api_key", KEY)
    monkeypatch.setattr(security, "FAILED_LOGIN_DELAY_SECONDS", 0)


@pytest.fixture
def client():
    return TestClient(main.app, follow_redirects=False)


@pytest.mark.parametrize(("method", "path"), PROTECTED)
def test_protected_endpoints_need_the_key(keyed, client, method, path):
    assert client.request(method, path).status_code == 401
    assert client.request(method, path, headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.request(method, f"{path}?api_key={KEY}&key={KEY}").status_code == 401


def test_every_changing_route_is_protected():
    modules = [
        importlib.import_module(f"app.{path.stem}")
        for path in (Path(main.__file__).parent).glob("*.py")
        if path.stem != "__init__"
    ]
    routers = [module.router for module in modules if hasattr(module, "router")]
    routes = [route for router in (*routers, main.app) for route in router.routes if isinstance(route, APIRoute)]
    changing = {(method, route.path) for route in routes for method in route.methods - {"GET", "HEAD"}}
    unprotected = {
        (method, route.path)
        for route in routes
        for method in route.methods - {"GET", "HEAD"}
        if all(dependency.call is not security.require_api_key for dependency in route.dependant.dependencies)
    }
    assert {route for route in PROTECTED if route[0] != "GET"} <= changing
    assert unprotected == {("POST", "/debug/login"), ("POST", "/debug/logout")}


@pytest.mark.parametrize("headers", [{"X-API-Key": KEY}, {"Authorization": f"Bearer {KEY}"}])
def test_key_in_a_header_opens_the_endpoints(keyed, client, headers):
    assert client.get("/v1/debug/requests", headers=headers).status_code == 200
    # Past the guard: the body is checked next, so nothing is sent to Spotify here.
    assert client.post("/v1/control/seek", headers=headers, json={}).status_code == 422


def test_without_a_configured_key_everything_behaves_as_before(client, monkeypatch, caplog):
    monkeypatch.setattr(runtime.settings, "bridge_api_key", "  ")

    assert client.get("/v1/debug/requests").status_code == 200
    assert client.get("/debug").status_code == 200
    assert client.post("/v1/control/seek", json={}).status_code == 422

    with caplog.at_level(logging.WARNING):
        security.warn_if_open(runtime.settings)
    assert [record.levelname for record in caplog.records] == ["WARNING"]
    assert "BRIDGE_API_KEY" in caplog.text


def test_startup_warns_once_and_never_logs_the_key(monkeypatch, caplog):
    with caplog.at_level(logging.WARNING), TestClient(main.app):
        pass
    assert caplog.text.count("BRIDGE_API_KEY is not set") == 1

    caplog.clear()
    monkeypatch.setattr(runtime.settings, "bridge_api_key", KEY)
    with caplog.at_level(logging.DEBUG), TestClient(main.app):
        pass
    assert "BRIDGE_API_KEY" not in caplog.text
    assert KEY not in caplog.text


def test_read_only_endpoints_stay_open(keyed, client, monkeypatch):
    monkeypatch.setattr(runtime.broker, "current_state", PlaybackSnapshot(title="Song"))
    for path in ("/health", "/health/live", "/v1/state", "/v1/knob/config", "/v1/knob/status", "/v1/knob/snapshot"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert KEY not in response.text
    assert client.get("/v1/knob/art/test-pattern.rgb565").status_code == 200


def test_debug_page_login_sets_a_strict_cookie(keyed, client):
    page = client.get("/debug")
    assert page.status_code == 401
    assert 'type="password"' in page.text
    assert "Setup Console" not in page.text

    assert client.post("/debug/login", data={"key": "wrong"}).status_code == 401

    response = client.post("/debug/login", data={"key": KEY})
    assert response.status_code == 303
    assert response.headers["location"] == "/debug"
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie
    assert "SameSite=strict" in cookie
    assert KEY not in cookie

    assert "Setup Console" in client.get("/debug").text
    assert client.get("/v1/debug/status").status_code == 200

    client.post("/debug/logout")
    assert client.get("/debug").status_code == 401


def test_cookie_changes_need_the_same_origin(keyed, client):
    client.post("/debug/login", data={"key": KEY})

    assert client.post("/v1/control/seek", json={}).status_code == 401
    for origin, expected in (("http://testserver:9000", 401), ("null", 401), ("http://testserver", 422)):
        response = client.post("/v1/control/seek", json={}, headers={"Origin": origin})
        assert response.status_code == expected, origin


def test_session_expires_and_cannot_be_forged():
    now = time.time()
    session = security.create_session(KEY, now=now)

    assert security.session_is_valid(session, KEY, now=now)
    assert not security.session_is_valid(session, KEY, now=now + security.SESSION_SECONDS + 1)
    assert not security.session_is_valid(session, "changed key", now=now)
    expires, signature = session.split(".")
    for forged in (f"{int(expires) + 1}.{signature}", f"{expires}.", "", ".", "abc.def", "é.é", f"-1.{signature}"):
        assert not security.session_is_valid(forged, KEY, now=now)


def test_login_rejects_an_oversized_form(keyed, client):
    assert client.post("/debug/login", content=b"key=" + b"x" * 5000).status_code == 413


def test_websocket_cannot_send_commands(keyed, client, monkeypatch):
    commands = []

    async def record(command):
        commands.append(command)
        return {}

    monkeypatch.setattr(command_flow, "handle_mqtt_command", record)
    monkeypatch.setattr(runtime.broker, "_mqtt_command_handler", record)
    monkeypatch.setattr(runtime.broker, "_mqtt_request_handler", record)
    with client.websocket_connect("/v1/ws") as websocket:
        assert websocket.receive_json()["event"] == "snapshot"
        websocket.send_json({"type": "next", "request_id": "ws-1"})
        websocket.send_text("play_pause")
    assert commands == []


class FakeOAuth:
    refresh_token_source = "runtime"

    def __init__(self):
        self.codes = []

    def authorize_url(self, state=None):
        return f"https://accounts.spotify.com/authorize?state={state}"

    async def exchange_code(self, code):
        self.codes.append(code)
        return {"expires_in": 3600}


@pytest.fixture
def oauth():
    fake = FakeOAuth()
    main.app.dependency_overrides[runtime.spotify_client] = lambda: fake
    yield fake
    main.app.dependency_overrides.clear()


def issued_state(client, **headers):
    response = client.get("/v1/auth/login", headers={"accept": "application/json", **headers})
    return re.search(r"state=(.+)$", response.json()["authorize_url"]).group(1)


def test_starting_a_spotify_login_needs_the_key(keyed, client, oauth):
    refused = client.get("/v1/auth/login", headers={"accept": "application/json"})
    assert refused.status_code == 401
    assert "state=" not in refused.text

    state = issued_state(client, **{"X-API-Key": KEY})
    assert len(state) >= 32
    # The browser returns from Spotify without the key; the state is the proof.
    assert client.get(f"/v1/auth/callback?code=c1&state={state}").status_code == 200
    assert client.get(f"/v1/auth/callback?code=c2&state={state}").status_code == 400
    assert oauth.codes == ["c1"]


def test_browser_gets_the_key_form_and_continues_to_spotify(keyed, client, oauth):
    browser = {"accept": "text/html"}
    page = client.get("/v1/auth/login", headers=browser)
    assert page.status_code == 401
    destination = re.search(r'name="destination" value="(\w+)"', page.text).group(1)

    again = client.post("/debug/login", data={"key": "wrong", "destination": destination})
    assert again.status_code == 401
    assert f'value="{destination}"' in again.text

    accepted = client.post("/debug/login", data={"key": KEY, "destination": destination})
    assert accepted.headers["location"] == "/v1/auth/login"
    onward = client.get("/v1/auth/login", headers=browser)
    assert onward.status_code == 302
    assert onward.headers["location"].startswith("https://accounts.spotify.com/authorize")


def test_the_form_cannot_send_people_elsewhere(keyed, client):
    response = client.post("/debug/login", data={"key": KEY, "destination": "https://evil.example"})
    assert response.headers["location"] == "/debug"
    page = client.post("/debug/login", data={"key": "wrong", "destination": '"><script>'})
    assert "<script>" not in page.text


def test_spotify_login_without_a_configured_key_is_as_before(client, oauth):
    state = issued_state(client)
    assert client.get(f"/v1/auth/callback?code=c1&state={state}").status_code == 200
    assert client.get("/v1/auth/login", headers={"accept": "text/html"}).status_code == 302


@pytest.mark.parametrize("query", ["code=evil", "code=evil&state=", "code=evil&state=guess"])
def test_callback_refuses_a_login_that_was_not_started_here(client, oauth, query):
    assert client.get(f"/v1/auth/callback?{query}").status_code == 400
    assert oauth.codes == []


def test_a_state_chosen_by_someone_else_is_not_accepted(client, oauth):
    # Another website can make a browser open this login URL with a state it knows.
    client.get("/v1/auth/login?state=chosen", headers={"accept": "text/html"})

    assert client.get("/v1/auth/callback?code=evil&state=chosen").status_code == 400
    assert oauth.codes == []


def test_oauth_state_expires():
    states = security.OAuthStates(ttl_seconds=-1)
    assert states.consume(states.issue()) is False


def test_api_key_default_is_empty():
    assert Settings(_env_file=None).bridge_api_key == ""
