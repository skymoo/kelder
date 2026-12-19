# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Adam Mercer
"""Which directories are attached to the machine, and by which sessions.

Each attached directory has <key>.path (its path) and <key>.lock, which every
session using it holds a shared lock on; one attached read-only also has
<key>.ro. A lock nobody holds means the
sessions are gone and the directory can be detached. .lock serializes all of
this between concurrent kelder runs.
"""
import contextlib
import fcntl
import hashlib
import os
from collections.abc import Callable, Collection, Generator
from pathlib import Path
from typing import Protocol

from . import machine, settings
from .settings import die, note

BUSY = ("only one set of directories can be attached at a time "
        "(set vm in the project's .kelder.toml, or KELDER_VM=<name>, for another machine)")


def state_dir() -> Path:
    base = settings.env("XDG_RUNTIME_DIR", os.path.join(settings.HOME, ".cache"))
    return Path(base) / "kelder" / settings.VM


def _open(path: str | os.PathLike[str]) -> int:
    return os.open(path, os.O_WRONLY | os.O_CREAT, 0o666)


@contextlib.contextmanager
def locked() -> Generator[None, None, None]:
    """Hold the machine's session lock: no session attaches or leaves meanwhile."""
    state = state_dir()
    state.mkdir(parents=True, exist_ok=True)
    fd = _open(state / ".lock")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def used() -> list[str]:
    """The directories sessions have attached to the machine and are still using."""
    held = []
    for path_file in sorted(state_dir().glob("*.path")):
        fd = _open(path_file.with_suffix(".lock"))
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            held.append(path_file.read_text())
        finally:
            os.close(fd)
    return held


class Machine(Protocol):
    """What a Session needs from the machine: the machine module, or a stand-in."""

    def start(self, directories: int = 0) -> bool: ...
    def stop(self) -> bool: ...
    def attached(self, d: str) -> bool: ...
    def make_room(self, directories: int) -> bool: ...
    def attach(self, d: str, readonly: bool = False) -> bool: ...
    def detach(self, d: str) -> bool: ...


class Session:
    """One kelder run: dirs is every directory it attaches, primary first.

    vm is what attaches and detaches (the machine module; a stand-in in tests).
    on_boot, if given, is called when this session is the one that boots the
    machine, before anything is attached and while other sessions wait.
    readonly is the directories among dirs that the guest is not to write to.
    """

    def __init__(self, dirs: list[str], state: str | os.PathLike[str] | None = None,
                 vm: Machine = machine, on_boot: Callable[[], None] | None = None,
                 readonly: Collection[str] = ()) -> None:
        self.dirs = dirs
        self.readonly = set(readonly)
        self.vm = vm
        self.on_boot = on_boot
        self.state = Path(state) if state else state_dir()
        self.state.mkdir(parents=True, exist_ok=True)
        self.glock = _open(self.state / ".lock")
        self.mylocks: list[int] = []

    def _key(self, d: str) -> Path:
        return self.state / hashlib.sha256(d.encode()).hexdigest()[:16]

    def sweep(self, only_free: bool = False, fatal: bool = True) -> None:
        """Detach directories no session is using.

        With only_free, stop there; otherwise also fail unless the directories
        still in use are exactly this session's set (mounts are machine-wide,
        so any other set would let one session see another's projects).
        A failed detach is fatal, or just reported when fatal is false.
        """
        used = []
        for path_file in sorted(self.state.glob("*.path")):
            lock_file = path_file.with_suffix(".lock")
            other = path_file.read_text()
            fd = _open(lock_file)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    if not only_free:
                        used.append(other)
                        if other not in self.dirs:
                            die(f"another kelder session is using {other}; {BUSY}")
                    continue
                if self.vm.attached(other) and not self.vm.detach(other):
                    if fatal:
                        die(f"could not detach {other}")
                    note(f"could not detach {other}")
                    continue
                path_file.unlink()
                lock_file.unlink()
                path_file.with_suffix(".ro").unlink(missing_ok=True)
            finally:
                os.close(fd)
        if used and any(d not in used for d in self.dirs):
            die(f"another kelder session is using {' '.join(used)}; {BUSY}")

    def attach(self) -> None:
        """Start the machine, attach this session's directories and lock them."""
        fcntl.flock(self.glock, fcntl.LOCK_EX)
        try:
            # Start the machine under the lock, so an exiting session can't stop
            # it between here and the attach.
            if self.vm.start(len(self.dirs)) and self.on_boot:
                self.on_boot()
            self.sweep()
            # After the sweep, a directory is only still attached if another
            # session has this same set, and then none of them is missing. So
            # when any is missing no session is in the machine, and the
            # backend may restart it to fit them.
            missing = [d for d in self.dirs if not self.vm.attached(d)]
            # A directory is attached one way for every session using it.
            for d in self.dirs:
                was = self._key(d).with_suffix(".ro").exists()
                if d not in missing and was != (d in self.readonly):
                    die(f"another kelder session has {d} attached "
                        f"{'read-only' if was else 'read-write'}; it cannot be attached "
                        f"{'read-write' if was else 'read-only'} until that session exits")
            if missing and not self.vm.make_room(len(missing)):
                die(f"could not make room in machine '{settings.VM}' for {len(missing)} directories")
            for d in missing:
                if not self.vm.attach(d, d in self.readonly):
                    die(f"could not attach {d}")
            for d in self.dirs:
                key = self._key(d)
                key.with_suffix(".path").write_text(d)
                if d in self.readonly:
                    key.with_suffix(".ro").touch()
                else:
                    key.with_suffix(".ro").unlink(missing_ok=True)
                fd = _open(key.with_suffix(".lock"))
                fcntl.flock(fd, fcntl.LOCK_SH)
                self.mylocks.append(fd)
        finally:
            fcntl.flock(self.glock, fcntl.LOCK_UN)

    def cleanup(self) -> None:
        """Release this session's directories; stop the machine if it was the last."""
        for fd in self.mylocks:
            os.close(fd)
        self.mylocks = []
        fcntl.flock(self.glock, fcntl.LOCK_EX)
        try:
            self.sweep(only_free=True, fatal=False)
            if not any(self.state.glob("*.path")):
                note(f"stopping machine '{settings.VM}'...")
                if not self.vm.stop():
                    note(f"could not stop machine '{settings.VM}'")
        finally:
            fcntl.flock(self.glock, fcntl.LOCK_UN)
