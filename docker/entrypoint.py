#!/usr/bin/env python3
"""Start the bridge as an unprivileged user.

Volumes written by older images belong to root. The container therefore starts as root, hands the
data folder to the bridge user, gives up root for good and only then starts the command.
"""

import os
import stat
import sys
from collections.abc import Callable
from pathlib import Path


UID = 10001
GID = 10001
# The data folder must be a dedicated one: changing the owner of a system folder breaks the image.
FORBIDDEN = {"/", "/app", "/bin", "/dev", "/etc", "/home", "/lib", "/proc", "/root", "/sbin", "/sys", "/tmp", "/usr", "/var"}


def fail(message: str) -> None:
    print(f"entrypoint: {message}", file=sys.stderr)
    raise SystemExit(1)


def data_folder() -> Path:
    folder = Path(os.environ.get("DATA_PATH") or "data/bridge-state.json").absolute().parent
    folder = Path(os.path.normpath(folder))
    if str(folder) in FORBIDDEN:
        fail(f"DATA_PATH must be inside a folder of its own, not directly in {folder}")
    return folder


def hand_over(folder: Path, chown: Callable[..., None] = os.chown) -> int:
    """Give every entry to the bridge user. Links are changed themselves and never followed."""
    changed = 0
    for root, folders, files in os.walk(folder, followlinks=False):
        for path in [root, *(os.path.join(root, name) for name in folders + files)]:
            info = os.lstat(path)
            if (info.st_uid, info.st_gid) == (UID, GID):
                continue
            if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                print(f"entrypoint: skipped {path}, it has more than one hard link", file=sys.stderr)
                continue
            chown(path, UID, GID, follow_symlinks=False)
            changed += 1
    return changed


def main(argv: list[str]) -> None:
    if not argv:
        fail("no command given")
    folder = data_folder()
    if os.getuid() == 0:
        try:
            folder.mkdir(parents=True, exist_ok=True)
            changed = hand_over(folder)
        except OSError as exc:
            fail(f"cannot give {folder} to user {UID}: {exc}")
        if changed:
            print(f"entrypoint: gave {changed} entries in {folder} to user {UID}", file=sys.stderr)
        os.setgroups([])
        os.setgid(GID)
        os.setuid(UID)
        os.environ["HOME"] = "/tmp"
    # Losing a renewed Spotify token silently would be worse than not starting.
    if not os.access(folder, os.W_OK | os.X_OK):
        fail(f"user {os.getuid()} cannot write to {folder}")
    os.execvp(argv[0], argv)


if __name__ == "__main__":
    main(sys.argv[1:])
