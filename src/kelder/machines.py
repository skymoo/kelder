# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Adam Mercer
"""Looking after the machines: `kelder self list`, `self stop`, `self clean`
and `self delete`.

A machine a session is using is never stopped, cleaned or deleted. All three
hold the machine's session lock while they work, so no session starts
meanwhile. Deleting asks first. `self clean -n` only reads, so it runs
whether or not a session is using the machine.
"""
import contextlib
import json
import shutil
import sys
import time
from collections.abc import Generator

from . import config, machine, provision, qemu, session, settings
from .settings import die, note, warn


@contextlib.contextmanager
def named(name: str) -> Generator[None, None, None]:
    """Make name the machine everything else acts on, for the length of the block."""
    if not config.VM_NAME.fullmatch(name):
        die(f"not a machine name: {name}")
    previous, settings.VM = settings.VM, name
    try:
        yield
    finally:
        settings.VM = previous


def size(nbytes: int) -> str:
    return f"{nbytes / (1 << 30):.1f} GiB"


def when(seconds: int | None) -> str:
    """A recorded time in local time, or - when there is no record."""
    return "-" if seconds is None else time.strftime("%Y-%m-%d %H:%M", time.localtime(seconds))


def listing() -> list[tuple[str, str, str, str, str, str]]:
    """A row for each machine: name, state, the disk's size on the host, when
    it was last started and last updated, attached directories."""
    rows = []
    for name in qemu.names():
        with named(name):
            attached = [d for d in qemu.mounts() if d != settings.GUEST_CLAUDE_STATE]
            rows.append((name, "running" if qemu.running() else "stopped",
                         size(qemu.disk_usage()), when(qemu.recorded("started")),
                         when(qemu.recorded("updated")), " ".join(attached) or "-"))
    return rows


def show() -> None:
    rows = listing()
    if not rows:
        print("No machines; 'kelder self setup' creates one.")
        return
    rows.insert(0, ("NAME", "STATE", "DISK", "STARTED", "UPDATED", "ATTACHED"))
    widths = [max(len(row[i]) for row in rows) for i in range(5)]
    for row in rows:
        print("  ".join([*(cell.ljust(width) for cell, width in zip(row, widths, strict=False)), row[5]]))


@contextlib.contextmanager
def existing(name: str) -> Generator[None, None, None]:
    """The machine name, existing, under its session lock."""
    with named(name), session.locked():
        if not machine.exists():
            die(f"machine '{name}' does not exist; see 'kelder self list'")
        yield


@contextlib.contextmanager
def idle(name: str) -> Generator[None, None, None]:
    """The machine name, existing and with no session using it, under its session lock."""
    with existing(name):
        used = session.used()
        if used:
            die(f"machine '{name}' is in use: a session has {' '.join(used)} attached")
        yield


def confirmed(question: str) -> bool:
    """Ask on the terminal; only y or yes is a yes, and no answer is a no."""
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        print()
        return False


def stop(name: str) -> None:
    with idle(name):
        if not qemu.running():
            print(f"Machine '{name}' is not running.")
            return
        note(f"stopping machine '{name}'...")
        if not machine.stop():
            die(f"could not stop machine '{name}'")


# uv is installed for the session's user, in a directory only sessions have
# on PATH. A machine without it has no cache to prune.
PRUNE_UV = """
export PATH="$HOME/.local/bin:$PATH"
command -v uv >/dev/null || exit 0
uv cache prune
"""

# Claude Code keeps the versions it updated from and has no command that
# removes them. All go but the one the claude command runs: removed when $1
# is remove, otherwise listed, each with its size in bytes.
OLD_CLAUDE = """
versions=$HOME/.local/share/claude/versions
current=$(readlink -f "$HOME/.local/bin/claude")
[[ -f $current && $current == "$versions"/* ]] || exit 0
for f in "$versions"/*; do
  if [[ $f == "$current" ]]; then
    continue
  elif [[ $1 == remove ]]; then
    rm -f -- "$f"
  else
    echo "$(stat -c %s -- "$f") ${f##*/}"
  fi
done
"""


def guest_usage() -> int | None:
    """The bytes in use on the guest's disk, or None if the guest didn't say."""
    out = machine.guest("df", "--sync", "-B1", "--output=used", "/", capture="out")[1].split()
    return int(out[-1]) if out and out[-1].isdigit() else None


def unused_images(root: list[str]) -> tuple[list[str], int | None]:
    """The container images no container uses, and the bytes removing them
    frees; None if podman didn't say. They are the session user's, or with
    the prefix that makes a guest command root's, root's."""
    def asked(*cmd: str) -> str:
        return machine.guest(*root, "podman", *cmd, "--format", "json", capture="out")[1]

    # Images that share layers do not free the sum of their sizes; podman works it out.
    try:
        images = [image for image in json.loads(asked("images")) if not image["Containers"]]
        names = [(image["Names"] or [image["Id"][:12]])[0] for image in images]
        if not images:
            return [], 0
        return names, next(row["RawReclaimable"] for row in json.loads(asked("system", "df"))
                           if row["Type"] == "Images")
    except (ValueError, KeyError, TypeError, StopIteration):
        return [], None


def old_claude() -> list[tuple[int, str]]:
    """Each Claude Code version a clean removes: its bytes and its name."""
    out = machine.guest("bash", "-c", OLD_CLAUDE, "_", "list", capture="out")[1]
    rows = [line.split(maxsplit=1) for line in out.splitlines()]
    return [(int(nbytes), version) for nbytes, version in rows if nbytes.isdigit()]


def listed(what: str, names: list[str]) -> str:
    return f"{what}: {' '.join(names)}" if names else what


IMAGES = "container images no container uses"
ROOT_IMAGES = "root's container images no container uses"
PACKAGES = "apt's downloaded packages"
VERSIONS = "old Claude Code versions"
CACHE = "uv's unused cache entries"


def show_rows(heading: str, rows: list[tuple[int | None, str]]) -> None:
    """Print the heading with the rows' total, then each row: its bytes, or
    ? when they aren't known, and what they are."""
    total = sum(nbytes for nbytes, _ in rows if nbytes is not None)
    print(f"{heading} {size(total)}:")
    for nbytes, what in rows:
        print(f"  {'?' if nbytes is None else size(nbytes):>9}  {what}")


def remove(name: str) -> bool:
    """Remove from the guest what can be downloaded again, say what each
    step freed, and give the space back to the host. False if a step
    failed; the rest still ran."""
    root = provision.asroot()
    images = unused_images([])[0]
    root_images = unused_images(root)[0] if root else []
    versions = [version for _, version in old_claude()]
    note(f"cleaning machine '{name}'...")
    ok = True
    rows: list[tuple[int | None, str]] = []
    usage = guest_usage()
    for task, freed, cmd in (
        ("remove unused container images", listed(IMAGES, images), ["podman", "image", "prune", "-a", "-f"]),
        # Those pulled or built with sudo. When sessions are root's, the step above removed them.
        *([("remove root's unused container images", listed(ROOT_IMAGES, root_images),
            [*root, "podman", "image", "prune", "-a", "-f"])] if root else []),
        ("remove apt's downloaded packages", PACKAGES, [*root, "apt-get", "clean"]),
        ("remove old Claude Code versions", listed(VERSIONS, versions), ["bash", "-c", OLD_CLAUDE, "_", "remove"]),
        ("prune uv's cache", CACHE, ["bash", "-c", PRUNE_UV]),
        ("give the freed space back to the host", "", [*root, "fstrim", "/"]),
    ):
        rc, out = machine.guest(*cmd, capture="all")
        if rc != 0:
            ok = False
            last = out.strip().splitlines()[-1:] or [f"exit {rc}"]
            warn(f"could not {task}: {last[0]}")
        if freed:
            left = guest_usage()
            rows.append((None if usage is None or left is None else max(0, usage - left), freed))
            usage = left
    show_rows(f"Cleaned machine '{name}', freeing", rows)
    return ok


def plan() -> list[tuple[int | None, str]]:
    """What a clean would remove, measured in the guest: the bytes, or None
    where they can't be known, and what they are. uv's cache is left out:
    uv cannot say what a prune would remove."""
    root = provision.asroot()
    images, reclaimable = unused_images([])
    root_images, root_reclaimable = unused_images(root) if root else ([], 0)
    apt = machine.guest(*root, "du", "-sb", "/var/cache/apt/archives", capture="out")[1].split()
    old = old_claude()
    return [
        (reclaimable, listed(IMAGES, images)),
        *([(root_reclaimable, listed(ROOT_IMAGES, root_images))] if root else []),
        (int(apt[0]) if apt and apt[0].isdigit() else None, PACKAGES),
        (sum(nbytes for nbytes, _ in old), listed(VERSIONS, [version for _, version in old])),
    ]


def clean(name: str, dry: bool = False) -> None:
    """Free disk space in the machine, or with dry only say what would go.
    A machine this had to start is stopped again."""
    with existing(name) if dry else idle(name):
        booted = machine.start()
        ok = True
        if dry:
            show_rows(f"Cleaning machine '{name}' would free at least", plan())
        else:
            ok = remove(name)
        if booted:
            note(f"stopping machine '{name}'...")
            if not machine.stop():
                die(f"could not stop machine '{name}'")
        if not ok:
            sys.exit(1)


def delete(name: str) -> None:
    with idle(name):
        state = "running" if qemu.running() else "stopped"
        if not confirmed(f"Delete machine '{name}' ({state}, {size(qemu.disk_usage())} on disk)?"):
            print(f"Machine '{name}' was not deleted.")
            sys.exit(1)
        if state == "running":
            note(f"stopping machine '{name}'...")
        if not machine.delete():
            die(f"could not delete machine '{name}'")
        # What sessions left about the directories they had attached.
        shutil.rmtree(session.state_dir(), ignore_errors=True)
        print(f"Deleted machine '{name}'.")


def run(command: str, args: list[str]) -> None:
    """Carry out `self list`, `self stop [NAME]`, `self clean [-n] [NAME]` or `self delete NAME`."""
    if command == "list":
        if args:
            die("usage: kelder self list")
        show()
    elif command == "stop":
        if len(args) > 1:
            die("usage: kelder self stop [NAME]")
        stop(args[0] if args else settings.VM)
    elif command == "clean":
        dry = args[:1] == ["-n"]
        args = args[1:] if dry else args
        if len(args) > 1:
            die("usage: kelder self clean [-n] [NAME]")
        clean(args[0] if args else settings.VM, dry)
    else:
        if len(args) != 1:
            die("usage: kelder self delete NAME")
        delete(args[0])
