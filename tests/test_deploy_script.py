"""Runs scripts/deploy.sh with real Git repositories and stand-ins for docker, ssh and the bridge."""

import json
import os
import re
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import main


ROOT = Path(__file__).resolve().parents[1]

# Images are files that contain a commit; the running container is a file with an image id.
DOCKER = r"""#!/usr/bin/env bash
set -eu
fake="$FAKE_STATE"
echo "$*" >> "$fake/calls"
image_file() { echo "$fake/image-$(printf '%s' "$1" | tr ':/' '__')"; }
case "$1 ${2:-}" in
  "compose version") echo v2 ;;
  "compose ps") echo cid ;;
  "compose build")
    [ "${FAIL_BUILD:-}" = "" ] || exit 1
    [ "$(git rev-parse HEAD)" = "$BRIDGE_BUILD_COMMIT" ] || exit 1
    echo "sha256:$BRIDGE_BUILD_COMMIT" > "$(image_file project-bridge)" ;;
  "compose up")
    case "$*" in *--force-recreate*) ;; *) [ "${FAIL_UP:-}" = "" ] || exit 1 ;; esac
    cat "$(image_file project-bridge)" > "$fake/running" ;;
  "inspect -f") echo "$(cat "$fake/running") project-bridge" ;;
  "exec cid") exit 0 ;;
  "tag sha256:"*) echo "$2" > "$(image_file "$3")" ;;
  "tag "*) cat "$(image_file "$2")" > "$(image_file "$3")" ;;
  "image ls") ls "$fake" | sed -n 's/^image-spotify-bridge-rollback_//p' ;;
  "image rm") rm "$(image_file "$3")" ;;
  *) [ "$1" = cp ] || exit 9; echo '{"spotify_refresh_token":"t"}' > "$3" ;;
esac
"""
SSH = r"""#!/usr/bin/env bash
echo "ssh $3" >> "$FAKE_STATE/calls"
exec sh -c "$4"
"""
STAMPS = ["20250101T000000Z", "20250102T000000Z", "20250103T000000Z", "20250104T000000Z"]


def git(folder, *args):
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false"]
    result = subprocess.run(["git", *identity, *args], cwd=folder, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def commit(folder, **files):
    for name, text in files.items():
        (folder / name.replace("__", "/")).write_text(text)
    git(folder, "add", "-A")
    git(folder, "commit", "-m", "change")
    return git(folder, "rev-parse", "HEAD")


class Server:
    """A computer with the source, a remote repository, and a server checkout one commit behind."""

    def __init__(self, tmp_path):
        self.state = tmp_path / "state"
        self.state.mkdir()
        self.work = tmp_path / "work"
        (self.work / "scripts").mkdir(parents=True)
        (self.work / "app").mkdir()
        for name in ("deploy.sh", "verify_live_deployment.py"):
            shutil.copy(ROOT / "scripts" / name, self.work / "scripts" / name)
        (self.work / "docker-compose.yml").write_text("old compose\n")
        (self.work / ".gitignore").write_text(".env\n")
        git(self.work, "init", "-b", "main")
        self.old = commit(self.work, app__code="old\n")
        origin = tmp_path / "origin.git"
        git(tmp_path, "clone", "--bare", str(self.work), str(origin))
        git(self.work, "remote", "add", "origin", str(origin))
        self.project = tmp_path / "it's a project"
        git(tmp_path, "clone", str(origin), str(self.project))
        (self.project / ".env").write_text("SECRET=1\n")
        self.new = commit(self.work, app__code="new\n", app__added="new file\n")
        git(self.work, "push", "origin", "main")
        git(self.work, "fetch", "origin")
        (self.state / "running").write_text(f"sha256:{self.old}\n")

        self.tools = tmp_path / "bin"
        self.tools.mkdir()
        for name, text in (("docker", DOCKER), ("ssh", SSH)):
            (self.tools / name).write_text(text)
            (self.tools / name).chmod(0o755)
        self.health = {
            "spotify_configured": True,
            "spotify_refresh_token_source": "runtime",
            "mqtt_connected": True,
        }
        self.new_health = {}
        self.wrong_commit = False
        self.lose_mqtt_after_rollback = False
        self.http = HTTPServer(("127.0.0.1", 0), self._handler())
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def _handler(server):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                payload = TestClient(main.app).get(self.path).json()
                running = server.running
                payload.update(server.health)
                if server.lose_mqtt_after_rollback and "--force-recreate" in server.calls:
                    payload["mqtt_connected"] = False
                if running != server.old:
                    if self.path == "/health":
                        # A list holds the answers in order; the last one stays.
                        for key, values in server.new_health.items():
                            payload[key] = values.pop(0) if len(values) > 1 else values[0]
                    running = "wrong" if server.wrong_commit else running
                payload["build"] = {"commit": running, "ref": "main", "source": "git"}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode())

            def log_message(self, *_):
                pass

        return Handler

    def deploy(self, *args, **env):
        return subprocess.run(
            [
                "bash",
                str(self.work / "scripts" / "deploy.sh"),
                *("--path", str(self.project), "--base-url", f"http://127.0.0.1:{self.http.server_port}"),
                *("--attempts", "2", *args),
            ],
            env={
                **{key: value for key, value in os.environ.items() if not key.startswith(("DEPLOY_", "GIT_"))},
                "PATH": f"{self.tools}:{os.environ['PATH']}",
                "FAKE_STATE": str(self.state),
                "DEPLOY_PAUSE_SECONDS": "0",
                **env,
            },
            capture_output=True,
            text=True,
            timeout=60,
        )

    @property
    def running(self):
        return (self.state / "running").read_text().strip().removeprefix("sha256:")

    @property
    def calls(self):
        path = self.state / "calls"
        return path.read_text() if path.exists() else ""

    def assert_checkout(self, expected):
        assert git(self.project, "rev-parse", "HEAD") == expected
        assert git(self.project, "symbolic-ref", "--short", "HEAD") == "main"
        assert git(self.project, "status", "--porcelain", "--untracked-files=no") == ""
        assert (self.project / ".env").read_text() == "SECRET=1\n"

    def assert_old_routine_works(self):
        """The way updates were made before this script, with one more commit."""
        newer = commit(self.work, app__code="newer\n")
        git(self.work, "push", "origin", "main")
        git(self.project, "pull", "--ff-only")
        self.assert_checkout(newer)


@pytest.fixture
def server(tmp_path):
    server = Server(tmp_path)
    yield server
    server.http.shutdown()


@pytest.mark.parametrize("host", [[], ["--host", "user@server"]])
def test_deploy_fast_forwards_builds_and_verifies(server, host):
    result = server.deploy(*host)

    assert result.returncode == 0, result.stderr + result.stdout
    assert server.running == server.new
    server.assert_checkout(server.new)
    [backup] = (server.project / "backups").iterdir()
    assert backup.stat().st_mode & 0o777 == 0o700
    assert (backup / "bridge-state.json").stat().st_mode & 0o077 == 0
    assert server.old in (backup / "version.txt").read_text()
    assert ("ssh user@server" in server.calls) is bool(host)
    server.assert_old_routine_works()


@pytest.mark.parametrize("failure", [{"wrong_commit": True}, {"FAIL_UP": "1"}])
def test_failed_deployment_rolls_back_completely(server, failure):
    server.wrong_commit = failure.pop("wrong_commit", False)

    result = server.deploy(**failure)

    assert result.returncode == 1
    assert "rolled back" in result.stdout
    assert server.running == server.old
    server.assert_checkout(server.old)
    assert not (server.project / "app" / "added").exists()
    server.assert_old_routine_works()


def test_failed_build_never_touches_the_running_container(server):
    result = server.deploy(FAIL_BUILD="1")

    assert result.returncode != 0
    assert "kept running" in result.stdout
    assert server.running == server.old
    assert "compose up" not in server.calls
    server.assert_checkout(server.old)


@pytest.mark.parametrize(
    ("broken", "message"),
    [
        ({"spotify_configured": [False]}, "Spotify is not configured"),
        ({"spotify_refresh_token_source": ["environment"]}, "the Spotify token was runtime, now environment"),
        ({"mqtt_connected": [False]}, "MQTT is not connected"),
    ],
)
def test_a_lost_connection_rolls_back(server, broken, message):
    server.new_health = broken

    result = server.deploy()

    assert result.returncode == 1
    assert message in result.stdout
    assert server.running == server.old


def test_a_connection_may_need_some_time(server):
    # Each attempt reads /health twice: once for the contract and once for the connections.
    server.new_health = {"mqtt_connected": [False, False, True]}

    result = server.deploy()

    assert result.returncode == 0, result.stdout
    assert "waiting: MQTT is not connected" in result.stdout


def test_what_did_not_work_before_is_not_required(server):
    server.health = {"spotify_configured": False, "spotify_refresh_token_source": "none", "mqtt_connected": False}

    assert server.deploy().returncode == 0


def test_connections_are_shown_after_a_rollback(server):
    server.wrong_commit = True
    result = server.deploy()
    assert "now: Spotify configured yes, token runtime, MQTT connected yes" in result.stdout
    assert "WARNING" not in result.stdout


def test_a_rollback_without_mqtt_is_pointed_out(server):
    server.wrong_commit = True
    server.lose_mqtt_after_rollback = True
    result = server.deploy()
    assert result.returncode == 1
    assert "rolled back" in result.stdout
    assert "MQTT connected no" in result.stdout
    assert "WARNING" in result.stdout


def test_the_way_back_by_hand_is_printed_before_the_start(server):
    lines = server.deploy().stdout.splitlines()
    start = lines.index("deploy: starting")
    before = "\n".join(lines[:start])
    assert f"git reset --keep {server.old}" in before
    assert "docker tag spotify-bridge-rollback:" in before
    assert "docker compose up -d --no-build --force-recreate spotify-bridge" in before


def local_change(server):
    (server.project / "docker-compose.yml").write_text("changed on the server\n")


def untracked_code(server):
    (server.project / "app" / "extra.py").write_text("x = 1\n")


def detached(server):
    git(server.project, "checkout", "--detach")


def not_pushed(server):
    commit(server.work, app__code="only here\n")


def diverged(server):
    commit(server.project, app__code="made on the server\n")


def no_repository(server):
    shutil.rmtree(server.project / ".git")


@pytest.mark.parametrize(
    ("prepare", "message"),
    [
        (local_change, "local changes"),
        (untracked_code, "local changes"),
        (detached, "not on a branch"),
        (not_pushed, "push it first"),
        (diverged, "cannot be fast-forwarded"),
        (no_repository, "server is not ready"),
    ],
)
def test_unsafe_checkouts_are_refused_before_any_change(server, prepare, message):
    prepare(server)

    result = server.deploy()

    assert result.returncode == 1
    assert message in result.stderr
    assert not (server.project / "backups").exists()
    assert "tag" not in server.calls
    assert server.running == server.old


def test_dry_run_changes_nothing(server):
    before = git(server.project, "for-each-ref")

    result = server.deploy("--dry-run")

    assert result.returncode == 0, result.stderr
    assert not (server.project / "backups").exists()
    assert git(server.project, "for-each-ref") == before
    server.assert_checkout(server.old)


def old_backups(server):
    for stamp in STAMPS:
        (server.project / "backups" / stamp).mkdir(parents=True)
        (server.state / f"image-spotify-bridge-rollback_{stamp}").write_text("sha256:x\n")
    (server.project / "backups" / "my own copy").mkdir()


def kept(server):
    folders = {path.name for path in (server.project / "backups").iterdir()}
    images = {path.name.split("_", 1)[1] for path in server.state.glob("image-spotify-bridge-rollback_*")}
    assert folders - {"my own copy"} == images
    assert "my own copy" in folders
    return images


@pytest.mark.parametrize(("keep", "old_ones"), [([], STAMPS[2:]), (["--keep", "1"], []), (["--keep", "9"], STAMPS)])
def test_only_the_newest_backups_are_kept(server, keep, old_ones):
    old_backups(server)

    result = server.deploy(*keep)

    assert result.returncode == 0, result.stderr
    [current] = set(re.findall(r"rollback:(\S+)", result.stdout))
    assert kept(server) == {*old_ones, current}


def test_the_backup_of_this_run_survives_a_wrong_clock(server):
    future = "20990101T000000Z"
    (server.project / "backups" / future).mkdir(parents=True)

    result = server.deploy("--keep", "1")

    assert result.returncode == 0, result.stderr
    [backup] = (server.project / "backups").iterdir()
    assert backup.name != future


def test_a_failed_deployment_removes_no_backup(server):
    old_backups(server)
    server.wrong_commit = True

    assert server.deploy().returncode == 1
    assert set(STAMPS) < kept(server)


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--path", "/x"], "--base-url is required"),
        (["--path", "/x", "--base-url", "http://x", "--keep", "0"], "--keep must be 1 or more"),
    ],
)
def test_wrong_options_are_refused(args, message):
    result = subprocess.run(
        ["bash", str(ROOT / "scripts" / "deploy.sh"), *args], capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 1
    assert message in result.stderr
