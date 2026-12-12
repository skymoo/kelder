# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Adam Mercer
"""Create and provision the guest that kelder runs Claude Code in.

Run it as `kelder self setup`. Safe to re-run: it updates packages,
config and testvm on an existing machine. The machine has no project
mounted; kelder attaches one when it runs. A machine setup had to start
is stopped again when it is done. Claude's state lives on the
host in $KELDER_CLAUDE_STATE, so the machine is disposable. Run from a project
with a .kelder.toml, it sets up that project's machine and installs the
packages the file lists; from one with a mise config, it installs the
tools that lists (see mise.py).

  KELDER_VM=name kelder self setup   machine name
"""
import base64
import json
import os
import subprocess
import time
from importlib.resources import files

from . import machine, mise, session, settings
from .machine import guest, guest_ok
from .settings import die, note, warn

PACKAGES = [
    # base
    "ca-certificates",
    "curl",
    "git",
    "iproute2",
    "openssh-client",
    "procps",
    "psmisc",
    "python3",
    # project tooling
    "make",
    "shellcheck",
    # uv is installed separately: see UV below
    # tools a project lists in its mise.toml; from mise's own repository,
    # which update_guest adds first (see mise.py)
    "mise",
    # containers
    "crun",
    "podman",
    "slirp4netns",
    "uidmap",
    # VMs (testvm)
    "genisoimage",
    "ovmf",
    "qemu-system-x86",
    "qemu-utils",
]

# Files from this package's guest/ directory, with where they go in the guest.
GUEST_FILES = [
    ("testvm", "/usr/local/bin/testvm", "755"),
    ("smoketest", "/usr/local/bin/smoketest", "755"),
]

# Where the guest records when its packages were last brought up to date
# (seconds since the epoch), and how old that may get before a session that
# boots the machine updates it first.
STAMP = "/var/lib/kelder-updated"
UPDATE_DAYS = 7

# The weekly update mentions unused container images once they take this
# many bytes.
IMAGES_WORTH_A_NOTE = 1 << 30

# A session says so when less than this share of the guest's disk is free:
# the one that boots the machine before it starts, and each as it ends.
LOW_DISK = 0.10

# Upgrade everything and install the packages given, then remove what
# would otherwise pile up in the guest: packages nothing needs any more,
# old kernels among them, and the downloaded package files.
APT = """
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get -q -o Acquire::Retries=3 update
apt-get -q -y -o Acquire::Retries=3 full-upgrade
apt-get -q -y -o Acquire::Retries=3 install "$@"
apt-get -q -y autoremove
apt-get -q clean
"""

# Install uv with its standalone installer (there is no Debian package), or
# update the one already there. It goes in ~/.local/bin, which sessions have
# on PATH, so the installer is told to leave shell profiles alone.
# Download first: `curl | sh` reports success when curl fails.
UV = """
set -euo pipefail
export PATH="$HOME/.local/bin:$PATH" UV_NO_MODIFY_PATH=1
if command -v uv >/dev/null; then
  uv self update
else
  f=$(mktemp); trap "rm -f $f" EXIT
  curl -LsSf https://astral.sh/uv/install.sh -o "$f"; sh "$f"
fi
"""

# Claude Code updates itself in the background; this makes sure of it. A
# machine that doesn't have it yet is left for setup to install.
UPDATE_CLAUDE = """
export PATH="$HOME/.local/bin:$PATH"
command -v claude >/dev/null || exit 0
claude update
"""

# uv is installed for the session's user, in a directory only sessions have
# on PATH. A machine without it has no cache to prune.
PRUNE_UV = """
export PATH="$HOME/.local/bin:$PATH"
command -v uv >/dev/null || exit 0
uv cache prune
"""

# Claude Code keeps the versions it updated from and has no command that
# removes them. All go but the one the claude command runs: removed when $1
# is remove, and named as they go, otherwise listed, each with its size in bytes.
OLD_CLAUDE = """
versions=$HOME/.local/share/claude/versions
current=$(readlink -f "$HOME/.local/bin/claude")
[[ -f $current && $current == "$versions"/* ]] || exit 0
for f in "$versions"/*; do
  if [[ $f == "$current" ]]; then
    continue
  elif [[ $1 == remove ]]; then
    rm -f -- "$f" && echo "Removed old Claude Code version ${f##*/}"
  else
    echo "$(stat -c %s -- "$f") ${f##*/}"
  fi
done
"""

# podman reaches the session user's systemd over D-Bus. The user's bus comes
# with dbus-user-session, which podman brings in after that systemd has
# started, so its socket would only be there from the next boot; without it
# every podman command warns and falls back to cgroupfs. Root has no user
# systemd over ssh, and then there is nothing to start.
START_USER_BUS = "systemctl --user start dbus.socket 2>/dev/null || true"

WRITE_STAMP = 'date +%s >"$1"'

READ_STAMP = 'cat "$1" 2>/dev/null'

# Exec gives no stdin, so files travel base64-encoded as arguments: for
# each, its data, where it goes and its mode. A file is only written, and
# named, when the guest's copy is missing or its content or mode differs.
WRITE_FILES = """
set -e
tmp=$(mktemp); trap 'rm -f "$tmp"' EXIT
while (($#)); do
  printf %s "$1" | base64 -d >"$tmp"
  if ! cmp -s "$tmp" "$2" || [[ $(stat -c %a "$2") != "$3" ]]; then
    [[ -e $2 ]] && did=Updated || did=Installed
    install -D -m "$3" "$tmp" "$2"; echo "$did $2"
  fi
  shift 3
done
"""

SET_TIMEZONE = """
test -e "/usr/share/zoneinfo/$1" &&
  ln -sf "/usr/share/zoneinfo/$1" /etc/localtime && echo "$1" >/etc/timezone
"""

# The session is root but attached directories belong to the host user, so
# git refuses them as "dubious ownership". Trust every repository: the only
# ones root does not own are those attached from the host. It is written to
# the session user's ~/.gitconfig because libgit2, which tools such as
# git-cliff use in place of git, ignores GIT_CONFIG_* in the environment.
SAFE_DIRECTORY = ["git", "config", "--global", "--replace-all", "safe.directory", "*"]

CLAUDE_INSTALLED = 'test -x "$HOME/.local/bin/claude"'

# Download first: `curl | bash` without pipefail reports success when curl fails.
INSTALL_CLAUDE = """
set -euo pipefail; f=$(mktemp); trap "rm -f $f" EXIT
curl -fsSL https://claude.ai/install.sh -o "$f"; bash "$f"
"""

# Move state from before the state mount (Claude's default ~/.claude and
# ~/.claude.json in the machine) into the state directory. Only when the state
# directory is still empty, so it never overwrites anything; the old copy stays.
MIGRATE_STATE = """
state=$1
[[ -z $(ls -A "$state") && -e $HOME/.claude.json ]] || exit 0
echo "Copying existing Claude state from $HOME/.claude into the state directory..."
if [[ -d $HOME/.claude ]]; then cp -a "$HOME/.claude/." "$state/"; fi
cp -a "$HOME/.claude.json" "$state/.claude.json"
chmod 700 "$state"   # cp -a copied the source directory's mode onto it
"""


def asroot() -> list[str]:
    """The prefix that makes a guest command run as root."""
    return [] if guest("id", "-u", capture="out")[1].strip() == "0" else ["sudo"]


def write_guest_files() -> list[str]:
    """The guest command, for root, that writes this kelder's copy of each of GUEST_FILES."""
    args = []
    for name, dest, mode in GUEST_FILES:
        data = files("kelder").joinpath("guest", name).read_bytes()
        args += [base64.b64encode(data).decode(), dest, mode]
    return ["bash", "-c", WRITE_FILES, "_", *args]


def unused_images(root: list[str]) -> tuple[list[str], int | None]:
    """The container images no container uses, and the bytes removing them
    frees; None if podman didn't say. They are the session user's, or with
    the prefix that makes a guest command root's, root's."""
    def asked(*cmd: str) -> str:
        return guest(*root, "podman", *cmd, "--format", "json", capture="out")[1]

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


def update_guest(quiet: bool = False, extra: list[str] | None = None) -> tuple[int, str]:
    """Bring the guest up to date and record when.

    Adds mise's repository if it is missing, upgrades the packages, installs
    any missing from PACKAGES and extra, writes GUEST_FILES, installs or
    updates uv, and updates Claude Code if it is installed. Then removes the
    old Claude Code versions and prunes uv's cache, as `self clean` does.
    Returns (exit status, output) of the first step to fail,
    or (0, "") with the time recorded; the output is only collected when quiet.
    """
    capture = "all" if quiet else None
    root = asroot()
    for cmd in (
        [*root, "bash", "-c", mise.ENABLE_REPO],
        [*root, "bash", "-c", APT, "_", *PACKAGES, *(extra or [])],
        [*root, *write_guest_files()],
        ["bash", "-c", UV],   # as the session's user, like Claude Code
        ["bash", "-c", UPDATE_CLAUDE],
        ["bash", "-c", OLD_CLAUDE, "_", "remove"],
        ["bash", "-c", PRUNE_UV],
        [*root, "bash", "-c", WRITE_STAMP, "_", STAMP],
    ):
        rc, out = guest(*cmd, capture=capture)
        if rc != 0:
            return rc, out
    machine.record("updated")
    return 0, ""


def sync_guest_files() -> None:
    """Replace the guest's copies of GUEST_FILES that differ from this kelder's.

    Not part of the weekly update, so KELDER_NO_UPDATE does not skip it: kelder
    can be upgraded at any time. A failure is reported and the session
    goes ahead.
    """
    if settings.DRY_RUN:
        return
    rc, out = guest(*asroot(), *write_guest_files(), capture="all")
    if rc != 0:
        note(f"could not check the helper scripts in machine '{settings.VM}' (exit {rc}); "
             f"starting the session anyway. Its output:\n{out.strip()}")
        return
    for line in out.splitlines():
        did, _, dest = line.partition(" ")
        if did in ("Installed", "Updated"):
            note(f"{did.lower()} {dest} in machine '{settings.VM}'")


def on_boot() -> None:
    """What the session that boots the machine does before it starts Claude."""
    sync_guest_files()
    update_if_stale()
    note_low_disk()   # last, so it counts what an update removed


def note_low_disk() -> None:
    """Say so when the guest's disk is nearly full; nothing if the guest gave no figures."""
    if settings.DRY_RUN:
        return
    out = guest("df", "-B1", "--output=avail,size", "/", capture="out")[1].split()
    if len(out) < 2 or not (out[-2].isdigit() and out[-1].isdigit()):
        return
    avail, total = int(out[-2]), int(out[-1])
    if avail < total * LOW_DISK:
        note(f"machine '{settings.VM}' has {avail / (1 << 30):.1f} GiB free of {total / (1 << 30):.1f} GiB; "
             f"'kelder self clean {settings.VM}' frees space")


def update_if_stale() -> None:
    """Update the guest if its last update is over UPDATE_DAYS old or unknown.

    Called when a session boots the machine. KELDER_NO_UPDATE=1 skips it; a failed
    update is reported and the session goes ahead.
    """
    if os.environ.get("KELDER_NO_UPDATE") == "1" or settings.DRY_RUN:
        return
    stamp = guest("bash", "-c", READ_STAMP, "_", STAMP, capture="out")[1].strip()
    if stamp.isdigit():
        machine.record("updated", int(stamp))   # machines older than the host's record
        days = int((time.time() - int(stamp)) // 86400)
        if days < UPDATE_DAYS:
            return
        when = f"last updated {days} days ago"
    else:
        when = "no record of an update"
    note(f"updating machine '{settings.VM}' ({when})...")
    rc, out = update_guest(quiet=True)
    if rc != 0:
        tail = "\n".join(out.splitlines()[-15:])
        note(f"update failed (exit {rc}); starting the session anyway. Its last output:\n{tail}")
        return
    # Images are not removed here: someone pulled them, and may still want them.
    root = asroot()
    unused = sum(nbytes or 0 for nbytes in (unused_images([])[1], unused_images(root)[1] if root else 0))
    if unused >= IMAGES_WORTH_A_NOTE:
        note(f"machine '{settings.VM}' has {unused / (1 << 30):.1f} GiB of container images no container "
             f"uses; 'kelder self clean {settings.VM}' removes them")


def host_checks() -> None:
    if not os.path.exists("/dev/kvm"):
        die("/dev/kvm not found on the host")
    nested = ""
    for module in ("kvm_intel", "kvm_amd"):
        try:
            with open(f"/sys/module/{module}/parameters/nested") as f:
                nested += f.read()
        except OSError:
            pass
    if "Y" not in nested and "1" not in nested:
        warn("nested virtualization looks disabled on the host; VMs inside the guest won't get KVM")
    machine.host_checks()


def host_timezone() -> str:
    """The host's timezone name, or "" if it can't be worked out."""
    # timedatectl first; /etc/localtime's target as a fallback for hosts
    # without systemd.
    try:
        p = subprocess.run(["timedatectl", "show", "-p", "Timezone", "--value"], check=False,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        if p.returncode == 0 and p.stdout.strip():
            return p.stdout.strip()
    except OSError:
        pass
    try:
        target = os.readlink("/etc/localtime")
    except OSError:
        return ""
    return target.split("zoneinfo/", 1)[1] if "zoneinfo/" in target else ""


def run(packages: list[str] | None = None, project: str | None = None,
        leave_running: bool = False) -> None:
    """Create and provision the machine.

    packages are a project's extra ones; project is its directory, if it has
    a mise config to install the tools of. A machine this had to start is
    stopped at the end, unless leave_running or a session is in it by then.
    """
    state = settings.GUEST_CLAUDE_STATE

    host_checks()
    os.makedirs(settings.CLAUDE_STATE, exist_ok=True)
    os.chmod(settings.CLAUDE_STATE, 0o700)   # holds Claude's login credentials

    # --- create / start ------------------------------------------------------
    booted = machine.ensure(os.path.realpath(settings.CLAUDE_STATE), state)

    # --- packages ------------------------------------------------------------
    print("Updating the guest: packages, uv and Claude Code...")
    if packages:
        print(f"Extra packages for this project: {' '.join(packages)}")
    if update_guest(extra=packages)[0] != 0:
        die("could not update the guest")
    guest("bash", "-c", START_USER_BUS)   # as the session's user
    root = asroot()

    # --- guest config --------------------------------------------------------
    tz = host_timezone()
    if tz:
        print(f"Setting the guest timezone to {tz}...")
        if guest(*root, "bash", "-c", SET_TIMEZONE, "_", tz)[0] != 0:
            warn(f"could not set the guest timezone to {tz}; leaving it unchanged")
    else:
        warn("could not work out the host timezone; the guest stays on its default")

    if guest(*SAFE_DIRECTORY)[0] != 0:   # as the session's user, like Claude Code
        die("could not mark repositories as safe for git in the guest")

    # --- Claude Code ---------------------------------------------------------
    if not guest_ok("bash", "-c", CLAUDE_INSTALLED):
        print("Installing Claude Code...")
        guest("bash", "-c", INSTALL_CLAUDE)
        if not guest_ok("bash", "-c", CLAUDE_INSTALLED):
            die("Claude Code installer ran but claude is missing")

    if guest("bash", "-c", MIGRATE_STATE, "_", state)[0] != 0:
        die("could not copy the existing Claude state into the state directory")

    # --- smoke tests ---------------------------------------------------------
    print("Checking KVM and podman in the guest...")
    if not guest_ok("test", "-r", "/dev/kvm", "-a", "-w", "/dev/kvm"):
        die("/dev/kvm missing or not accessible in the guest")
    # A paused VM (-S) stays up until timeout kills it (124); a KVM error exits sooner.
    rc = guest("timeout", "3", "qemu-system-x86_64", "-accel", "kvm", "-display", "none",
               "-nodefaults", "-S", capture="all")[0]
    if rc != 124 and not settings.DRY_RUN:
        die(f"QEMU could not start a KVM guest (exit {rc}); check nested virtualization")
    if guest("podman", "info", capture="drop")[0] != 0:
        die("podman is installed but not working")

    # --- the project's tools ------------------------------------------------
    # Last: with no session open, detaching the project stops the machine.
    if project:
        print(f"Installing the tools listed in {project}'s mise config...")
        if not mise.install(project):
            die(f"could not install the tools listed in {project}'s mise config")

    # Nothing was using a machine that had to be started, so nothing is left
    # to need it, unless a session came along since. Left running it would
    # hold its memory until some later session stopped it.
    if booted and not leave_running:
        with session.locked():
            if machine.running() and not session.used():
                note(f"stopping machine '{settings.VM}'...")
                if not machine.stop():
                    warn(f"could not stop machine '{settings.VM}'")

    print("Setup done. Run kelder from a project directory, or: kelder self -C DIR")
