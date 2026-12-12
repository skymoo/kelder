# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Adam Mercer
"""Settings every module shares, and how kelder reports to the user."""
import os
import sys
from typing import Literal, NoReturn

PROG = "kelder"
HOME = os.path.expanduser("~")

# What a command's output is done with; see qemu.run.
Capture = Literal["all", "out", "drop"] | None


def env(name: str, default: str) -> str:
    """An environment variable, with empty treated as unset."""
    return os.environ.get(name) or default


# The machine. `self smoketest` changes it to its throwaway machine.
VM = env("KELDER_VM", "kelder")
# Claude's state (login, settings, history, memory) lives on the host so the
# machine can be thrown away and rebuilt. It is mounted into the machine at
# boot, and sessions point CLAUDE_CONFIG_DIR at it.
CLAUDE_STATE = env(
    "KELDER_CLAUDE_STATE",
    os.path.join(env("XDG_DATA_HOME", os.path.join(HOME, ".local/share")), "kelder/claude"),
)
# Overridable so the tests can run the guest side locally; nothing else should set it.
GUEST_CLAUDE_STATE = env("GUEST_CLAUDE_STATE", "/var/lib/kelder")
# Where the machine sees the host's cache of base images, read-only, so that
# testvm need not download what the host has. Overridable like the above.
GUEST_IMAGES = env("GUEST_IMAGES", "/var/cache/kelder/images")
# KELDER_DRY_RUN=1 prints the commands that would start, change and enter the
# machine, and runs none.
DRY_RUN = os.environ.get("KELDER_DRY_RUN") == "1"
# What these were called up to 0.0.9, without the KELDER_ prefix.
OLD_NAMES = ("VM", "CLAUDE_STATE", "NO_UPDATE", "DRY_RUN")


def note(msg: str) -> None:
    print(f"{PROG}: {msg}", file=sys.stderr)


def warn(msg: str) -> None:
    print(f"warning: {msg}", file=sys.stderr)


def die(msg: str) -> NoReturn:
    note(msg)
    sys.exit(1)


def refuse_old_names() -> None:
    """Stop if a variable is set under its old name only.

    Ignoring it would be worse: DRY_RUN=1 typed from habit would run the
    commands, and VM=name would act on another machine. To go at 0.1.0.
    """
    for old in OLD_NAMES:
        if os.environ.get(old) and not os.environ.get(f"KELDER_{old}"):
            die(f"the environment variable {old} is now KELDER_{old}; set that, or unset {old}")
