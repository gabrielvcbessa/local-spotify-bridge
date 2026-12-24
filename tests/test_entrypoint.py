import importlib.util
import os
from pathlib import Path

import pytest


SPEC = importlib.util.spec_from_file_location(
    "bridge_entrypoint", Path(__file__).resolve().parents[1] / "docker" / "entrypoint.py"
)
entrypoint = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(entrypoint)


@pytest.mark.parametrize("data_path", ["/state.json", "/etc/state.json", "/data/../state.json", "/tmp/x.json"])
def test_system_folders_are_refused(monkeypatch, data_path):
    monkeypatch.setenv("DATA_PATH", data_path)
    with pytest.raises(SystemExit):
        entrypoint.data_folder()


def test_ownership_covers_everything_and_never_follows_links(tmp_path):
    data = tmp_path / "data"
    (data / "art-cache").mkdir(parents=True)
    (data / "art-cache" / "a").write_text("a")
    (data / "bridge-state.json").write_text("{}")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "passwd").write_text("x")
    os.symlink(outside, data / "link")
    calls = []

    entrypoint.hand_over(data, lambda path, uid, gid, **options: calls.append((str(path), uid, gid, options)))

    assert {call[0] for call in calls} == {
        str(data / name) if name else str(data) for name in ("", "art-cache", "art-cache/a", "bridge-state.json", "link")
    }
    assert all(call[1:] == (10001, 10001, {"follow_symlinks": False}) for call in calls)


def test_correct_owner_is_left_alone(tmp_path, monkeypatch):
    info = tmp_path.stat()
    monkeypatch.setattr(entrypoint, "UID", info.st_uid)
    monkeypatch.setattr(entrypoint, "GID", info.st_gid)
    assert entrypoint.hand_over(tmp_path, lambda *_, **__: pytest.fail("no change needed")) == 0


def run_main(monkeypatch, folder, uid):
    steps = []
    monkeypatch.setenv("DATA_PATH", str(folder / "state.json"))
    monkeypatch.setenv("HOME", "/root")
    monkeypatch.setattr(entrypoint.os, "getuid", lambda: uid)
    monkeypatch.setattr(entrypoint, "hand_over", lambda path: steps.append(("chown", path)) or 1)
    for name in ("setgroups", "setgid", "setuid"):
        monkeypatch.setattr(entrypoint.os, name, lambda value, name=name: steps.append((name, value)))
    monkeypatch.setattr(entrypoint.os, "execvp", lambda name, argv: steps.append(("exec", argv)))
    entrypoint.main(["uvicorn", "app"])
    return steps


def test_root_is_given_up_before_the_command_starts(monkeypatch, tmp_path):
    folder = tmp_path / "new"
    assert run_main(monkeypatch, folder, 0) == [
        ("chown", folder),
        ("setgroups", []),
        ("setgid", 10001),
        ("setuid", 10001),
        ("exec", ["uvicorn", "app"]),
    ]


def test_an_unprivileged_start_skips_the_ownership(monkeypatch, tmp_path):
    assert run_main(monkeypatch, tmp_path, 1000) == [("exec", ["uvicorn", "app"])]


def test_unwritable_data_stops_the_start(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(entrypoint.os, "access", lambda *_: False)
    with pytest.raises(SystemExit):
        run_main(monkeypatch, tmp_path, 1000)
    assert "cannot write" in capsys.readouterr().err
