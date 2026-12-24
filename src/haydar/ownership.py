"""Process ownership of a local profile, independent of Qt and batch locks."""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from pathlib import Path

from haydar import config


class ProfileBusy(RuntimeError):
    pass


_guard = threading.RLock()
_owners: dict[Path, tuple[int, int]] = {}


@contextmanager
def profile_writer(label: str, *, shared: bool = False):
    """Only internal workers may borrow the current process's ownership.

    Byte zero is the OS lock. The rest is diagnostic only, so stale text
    after a crash never prevents startup. Keep it outside the uninstall tree.
    """
    root = config.HAYDAR_DIR.resolve()
    path = root.with_name(root.name + ".writer.lock")
    with _guard:
        if shared and path in _owners:
            fd, users = _owners[path]
            _owners[path] = fd, users + 1
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                try:
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    os.lseek(fd, 1, os.SEEK_SET)
                    owner = os.read(fd, 256).decode(errors="replace") or "another Haydar process"
                    raise ProfileBusy(
                        f"Profile {root} is in use by {owner}. Quit Haydar from the tray, "
                        "stop the watcher with Ctrl+C, or wait for the command to finish."
                    ) from exc
                os.lseek(fd, 1, os.SEEK_SET)
                os.write(fd, f"{label} (PID {os.getpid()})".encode())
                os.ftruncate(fd, os.lseek(fd, 0, os.SEEK_CUR))
                _owners[path] = fd, 1
            except BaseException:
                os.close(fd)
                raise
    try:
        yield
    finally:
        with _guard:
            fd, users = _owners[path]
            if users == 1:
                del _owners[path]
                os.close(fd)
            else:
                _owners[path] = fd, users - 1


def store_ownership(store: object, label: str):
    """Keep ownership until explicit close or disposal of a standalone store."""
    from contextlib import ExitStack
    from weakref import finalize

    lease = ExitStack()
    lease.enter_context(profile_writer(label, shared=True))
    return finalize(store, lease.close)
