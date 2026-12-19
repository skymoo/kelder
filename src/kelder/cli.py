# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Adam Mercer
"""The kelder command.

Only arguments after `self` are kelder's; everything else goes to
claude. `kelder -- self ...` gives claude a prompt starting with "self".

Each directory is attached at the same path it has on the host and detached
when the last session using it exits. Only one set of directories is attached
at a time, so Claude never sees a project it wasn't given; a second session
for a different set is refused (a project's .kelder.toml, or KELDER_VM=<name>, runs it
in a separate machine).
"""
import importlib.metadata
import json
import os
import re
import shlex
import signal
import socket
import sys
import time
from collections.abc import Collection, Sequence
from pathlib import Path
from types import FrameType
from typing import NoReturn

from . import config, machine, mise, settings
from .session import Session
from .settings import die, note

USAGE = """\
Usage: kelder [--] [CLAUDE_ARGS...]
       kelder self [-C DIR] [-a DIR]... [-R DIR]... [-P PORT]...
                   [--] [CLAUDE_ARGS...]
       kelder self shell [-C DIR] [-a DIR]... [-R DIR]... [-P PORT]...
                         [-- COMMAND [ARG...]]
       kelder self COMMAND
       kelder self clean [-n] [NAME]
       kelder self delete NAME
       kelder self stop [NAME]
       kelder self update [NAME]

Run Claude Code in the guest with DIR (default: the current
directory) attached at the same path it has on the host. Only arguments
after `self` are kelder's own.

Options (after self):
  -C DIR   attach and start Claude in DIR
  -a DIR   also attach DIR and give Claude access to it (repeatable)
  -R DIR   like -a, but the guest cannot write to DIR (repeatable)
  -P PORT  reach the guest's PORT at 127.0.0.1:PORT on the host while
           the session lasts; HOST:GUEST when the two numbers differ
           (repeatable)
  --       end of kelder options; the rest goes to claude

Commands (after self):
  clean      free disk space in the machine NAME, or this project's:
             unused container images, apt's and uv's caches and old
             Claude Code versions; refused while a session is using
             it. With -n it only says what it would remove
  delete     stop and delete the machine NAME, after asking; refused
             while a session is using it
  help       show this help
  list       list the machines: running or stopped, the size of
             their disks, when they were last started and
             updated, the directories attached
  setup      create and provision the machine (safe to re-run)
  shell      open a shell in the guest instead of starting Claude,
             with the same directories and environment; after
             --, run COMMAND there instead of a shell
  smoketest  test the host's QEMU, virtiofsd and ssh in a throwaway
             machine
  stop       stop the machine NAME, or this project's; refused while
             a session is using it
  update     update the machine NAME, or this project's, now: its
             packages, uv and Claude Code
  version    show kelder's version

Every other argument is passed to claude unchanged; run
`kelder --help` for Claude Code's options.

Project file (.kelder.toml in DIR):
  vm = "NAME"         the machine this project runs in
  packages = [...]    extra packages self setup installs in it
  memory = "NAME"     the memory folder its sessions use

User file (~/.config/kelder/config.toml), for projects without a
project file; a project file replaces its entry entirely:
  [projects."DIR"]    the same keys, for DIR and directories below it
  packages = [...]    packages self setup installs in every machine

Tools Debian does not package come from mise: self setup installs
what a mise.toml in DIR lists (see docs/tools.md).

Environment:
  KELDER_VM            machine name; overrides the project file
                       (default: kelder; kelder-test for self
                       smoketest)
  KELDER_CLAUDE_STATE  Claude's state directory on the host
                       (default: ~/.local/share/kelder/claude)
  KELDER_NO_UPDATE     1 skips the weekly package update when a
                       session boots the machine
  KELDER_DRY_RUN       1 prints the machine's commands instead of
                       running them
"""

COMMANDS = ("clean", "delete", "help", "list", "setup", "smoketest", "stop", "update", "version")

# What runs in the guest. It gets the primary directory, the state directory,
# the machine's name, the number of extra directories, the
# extra directories, then claude's arguments. GUEST_ENV and mise.GUEST_ENV set
# the session up; GUEST_CLAUDE or GUEST_SHELL follows them and starts what the session runs.
GUEST_ENV = """
dir=$1 state=$2 vm=$3 n=$4; shift 4
extra=("${@:1:n}"); shift "$n"
for d in "$dir" "${extra[@]}"; do
  mountpoint -q "$d" || { echo "kelder: $d is not attached in the guest" >&2; exit 1; }
done
mountpoint -q "$state" || { echo "kelder: Claude state directory is not mounted at $state; run kelder self setup" >&2; exit 1; }
cd "$dir"
# An API key or bearer token in the environment outranks the stored login
# and would silently bill the Console instead of the subscription.
unset ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN
export PATH="$HOME/.local/bin:$PATH" CLAUDE_CONFIG_DIR=$state
# The host user's global gitignore is not visible in the guest. A gitignore
# file in the state directory stands in for it, so files ignored on the
# host do not show up as untracked here.
if [[ -f $state/gitignore ]]; then
  export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.excludesFile "GIT_CONFIG_VALUE_0=$state/gitignore"
fi
# The directory is shared with the host, whose .venv points at the host's
# Python. Give uv in the guest an environment of its own in each project,
# named after the machine: one built in another machine points at that
# machine's Python.
export UV_PROJECT_ENVIRONMENT=.venv-$vm
# uv's cache is on the guest's disk and the environment is in the attached
# directory, so it can never hard-link between them; copy without warning.
export UV_LINK_MODE=copy
# Python would write its bytecode next to the source, in __pycache__
# directories the host then sees in the attached directory. Keep it on
# the guest's disk instead.
export PYTHONPYCACHEPREFIX=$HOME/.cache/pycache
"""

# Extra directories are passed as --add-dir=DIR: claude's --add-dir takes
# several values, and the separate form would swallow a following prompt.
GUEST_CLAUDE = """
command -v claude >/dev/null || { echo "kelder: claude is not installed in the guest; run kelder self setup" >&2; exit 127; }
exec claude "${extra[@]/#/--add-dir=}" "$@"
"""

# An interactive bash that reads what a login shell would, for the prompt and
# completion. It is not started as a login shell because /etc/profile sets
# PATH afresh, which would drop ~/.local/bin (uv, claude) and mise's shims;
# the rc file given here puts them back afterwards. Given a command, it
# runs that instead, with the environment set up above.
GUEST_SHELL = """
(($#)) && exec "$@"
exec bash --rcfile <(printf '%s\\n' '. /etc/profile' '[[ -f ~/.bashrc ]] && . ~/.bashrc' \\
  'export PATH="$MISE_DATA_DIR/shims:$HOME/.local/bin:$PATH"') -i
"""

# Prints each of the packages given that isn't installed in the guest.
MISSING_PACKAGES = """
for p in "$@"; do
  [[ $(dpkg-query -W -f '${db:Status-Status}' "$p" 2>/dev/null) == installed ]] || echo "$p"
done
"""


def parse_args(args: list[str]) -> tuple[str, str, list[str], list[str], list[tuple[int, int]], list[str]]:
    """Split the command line into (command, primary dir, extra dirs, read-only dirs, ports, claude's args).

    command is "run", "shell" or one of COMMANDS; for one of COMMANDS the last
    item is the command's own arguments, and for "shell" the command to run in
    the guest, if one was given. The read-only directories are among the extra ones.
    Each port is (the host's, the guest's).
    """
    # Parsed by hand, not with argparse: most of the command line is claude's,
    # and argparse takes every dash argument as its own. It rejects
    # `self -a DIR --resume ID` as an unrecognized option unless claude's
    # arguments always follow `--`, and parse_known_args would keep looking
    # for -C, -a, -R and -P among claude's arguments.
    primary, extra, readonly, ports, dashed = ".", [], [], [], False
    if args[:1] == ["self"]:
        sub = args[1] if len(args) > 1 else ""
        if sub in COMMANDS:
            return sub, primary, extra, readonly, ports, args[2:]
        if sub not in ("-C", "-a", "-R", "-P", "shell"):
            die(f"unknown command or option 'self {sub}'; see 'kelder self help'")
        args = args[2:] if sub == "shell" else args[1:]
        while args:
            if args[0] == "-C":
                if len(args) < 2:
                    die("-C needs a directory")
                primary, args = args[1], args[2:]
            elif args[0] in ("-a", "-R"):
                if len(args) < 2:
                    die(f"{args[0]} needs a directory")
                extra.append(args[1])
                if args[0] == "-R":
                    readonly.append(args[1])
                args = args[2:]
            elif args[0] == "-P":
                if len(args) < 2:
                    die("-P needs a port")
                ports.append(parse_port(args[1]))
                if [host for host, _ in ports].count(ports[-1][0]) > 1:
                    die(f"-P {args[1]}: port {ports[-1][0]} on the host is given twice")
                args = args[2:]
            elif args[0] == "--":
                args, dashed = args[1:], True
                break
            else:
                break
        if sub == "shell":
            if args and not dashed:
                die(f"'self shell' takes only -C, -a, -R, -P and -- COMMAND, not '{args[0]}'")
            return "shell", primary, extra, readonly, ports, args
    elif args[:1] == ["--"]:
        args = args[1:]
    return "run", primary, extra, readonly, ports, args


def parse_port(spec: str) -> tuple[int, int]:
    """What -P was given, PORT or HOST:GUEST, as (the host's port, the guest's)."""
    numbers = spec.split(":")
    if len(numbers) > 2 or not all(n.isascii() and n.isdigit() and 0 < int(n) < 65536 for n in numbers):
        die(f"-P {spec}: not a port (1 to 65535) or HOST:GUEST")
    return int(numbers[0]), int(numbers[-1])


def check_port(port: int) -> None:
    """Die unless the host's port is free to listen on at 127.0.0.1."""
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
        except OSError as e:
            die(f"-P: cannot listen on port {port} on this host: {e.strerror}")


def check_dir(path: str) -> str:
    """Resolve and check a directory to attach; returns its real path."""
    if not os.path.isdir(path):
        die(f"not a directory: {path}")
    d = os.path.realpath(path)
    if d in ("/", os.path.realpath(settings.HOME)):
        die(f"won't attach {d}; run kelder from a project directory")
    if ":" in d:
        die("can't attach a path containing ':'")
    state = os.path.realpath(settings.CLAUDE_STATE)
    if (d + "/").startswith(state + "/") or (state + "/").startswith(d + "/"):
        die(f"won't attach {d}: it overlaps Claude's state directory {state}")
    return d


def resume_command(dirs: list[str], since: float, default_vm: str = "kelder",
                   readonly: Collection[str] = (), ports: Sequence[tuple[int, int]] = ()) -> str | None:
    """The kelder command that resumes the session that just ended, or None.

    Claude's own hint says `claude --resume ID`, which doesn't work on the
    host. The ID is the name of the newest transcript written since `since`
    in the state directory's folder for the primary directory. default_vm is
    the machine the primary directory gets when KELDER_VM isn't set. readonly
    is the directories among dirs that were attached read-only, and ports
    what the session's -P options gave.
    """
    projects = Path(settings.CLAUDE_STATE) / "projects"
    # Claude names the folder after the directory with other characters
    # replaced by "-"; try that and the "/"-only form, whichever exists.
    folders = {re.sub(r"[^A-Za-z0-9]", "-", dirs[0]), dirs[0].replace("/", "-")}
    newest = None
    for folder in folders:
        for transcript in (projects / folder).glob("*.jsonl"):
            try:
                mtime = transcript.stat().st_mtime
            except OSError:
                continue
            if mtime >= since and (newest is None or mtime > newest[0]):
                newest = (mtime, transcript.stem)
    if newest is None:
        return None
    options = []
    if dirs[0] != os.path.realpath("."):
        options += ["-C", dirs[0]]
    for d in dirs[1:]:
        options += ["-R" if d in readonly else "-a", d]
    for host, guest in ports:
        options += ["-P", str(host) if host == guest else f"{host}:{guest}"]
    command = ["kelder", *(["self", *options, "--"] if options else []), "--resume", newest[1]]
    prefix = f"KELDER_VM={shlex.quote(settings.VM)} " if settings.VM != default_vm else ""
    return prefix + shlex.join(command)


def _terminate(signum: int, _frame: FrameType | None) -> NoReturn:
    """Turn a fatal signal into an exit, so cleanup still runs."""
    sys.exit(128 + signum)


def note_missing(cfg: config.Config, project: str) -> None:
    """Say which of the packages asked for and the project's mise tools are not installed; setup installs them."""
    if cfg.packages:
        missing = machine.guest("bash", "-c", MISSING_PACKAGES, "_", *cfg.packages, capture="out")[1].split()
        if missing:
            files = sorted({config.user_file() if p in cfg.everywhere else str(cfg.path) for p in missing})
            note(f"machine '{settings.VM}' lacks packages listed in {' and '.join(files)}: "
                 f"{' '.join(missing)}; run 'kelder self setup' to install them")
    if mise.configured(project):
        tools = mise.missing(project)
        if tools is None:
            note(f"machine '{settings.VM}' lacks mise, which installs the tools listed in {project}'s "
                 "mise config; run 'kelder self setup' to install it")
        elif tools:
            note(f"tools listed in {project}'s mise config are not installed for machine "
                 f"'{settings.VM}': {' '.join(tools)}; run 'kelder self setup' to install them")


def run_claude(primary: str, extra: list[str], claude_args: list[str],
               cfg: config.Config | None = None, shell: bool = False,
               readonly: list[str] | None = None, ports: list[tuple[int, int]] | None = None) -> int:
    """Attach the directories, run claude in the guest, clean up; returns its exit status.

    cfg is the primary directory's project file, if it has one. With shell,
    a shell is run in claude's place, or claude_args as a command in the guest.
    The guest cannot write to the directories in readonly, which are among extra.
    Each of ports is (the host's, the guest's): the first reaches the second
    while the session lasts.
    """
    cfg = cfg or config.Config()
    if cfg.memory and not shell:
        # Claude takes only the last --settings it is given, so one of the
        # user's would silently replace this one, or this one theirs.
        for arg in claude_args:
            if arg == "--":
                break
            if arg == "--settings" or arg.startswith("--settings="):
                die(f"--settings cannot be used with memory in {cfg.path}: Claude takes only one "
                    "--settings, and memory is passed as one")
        # Claude files memory under the project's path unless told otherwise.
        # The folder is named by its path in the guest; the "=" form keeps a
        # following prompt from being read as the option's value.
        folder = f"{settings.GUEST_CLAUDE_STATE}/memory/{cfg.memory}"
        claude_args = [f"--settings={json.dumps({'autoMemoryDirectory': folder})}", *claude_args]
    dirs = [check_dir(primary)]
    for d in extra:
        d = check_dir(d)
        if d not in dirs:
            dirs.append(d)
    ro = {check_dir(d) for d in readonly or ()}
    if dirs[0] in ro:
        die(f"-R {dirs[0]}: the primary directory cannot be read-only")
    ports = ports or []
    if not settings.DRY_RUN:
        for host, _ in ports:
            check_port(host)

    if not machine.exists():
        die(f"machine '{settings.VM}' does not exist; run 'kelder self setup' first")

    from . import provision
    session = Session(dirs, on_boot=provision.on_boot, readonly=ro)
    session.attach()
    signal.signal(signal.SIGTERM, _terminate)
    signal.signal(signal.SIGHUP, _terminate)
    # Let Ctrl-C reach Claude; kelder itself keeps going so cleanup still runs.
    signal.signal(signal.SIGINT, lambda *_: None)
    try:
        if cfg.packages or mise.configured(dirs[0]):
            note_missing(cfg, dirs[0])
        # Only ask for a TTY when there is one, so `kelder -p ... | less` and scripts work.
        tty = sys.stdin.isatty() and sys.stdout.isatty()
        script = GUEST_ENV + mise.GUEST_ENV + (GUEST_SHELL if shell else GUEST_CLAUDE)
        cmd = ["bash", "-c", script, "_", dirs[0], settings.GUEST_CLAUDE_STATE,
               settings.VM, str(len(dirs) - 1), *dirs[1:], *claude_args]
        if settings.DRY_RUN:
            return machine.session(tty, cmd, ports)
        started = time.time() - 2   # allow for coarse file timestamps
        rc = machine.session(tty, cmd, ports)
        # Again, where it stays on the terminal: Claude's window hid the one at boot.
        provision.note_low_disk()
        if tty and not shell:
            resume = resume_command(dirs, started, cfg.vm or "kelder", ro, ports)
            if resume:
                note(f"resume with: {resume}")
        return 128 - rc if rc < 0 else rc   # negative: killed by a signal
    finally:
        session.cleanup()


def main(argv: list[str] | None = None) -> None:
    command, primary, extra, readonly, ports, rest = parse_args(sys.argv[1:] if argv is None else argv)
    if command == "help":
        print(USAGE, end="")
        sys.exit(0)
    if command == "version":
        print("kelder", importlib.metadata.version("kelder"))
        sys.exit(0)
    settings.refuse_old_names()
    if command == "smoketest":
        from . import smoketest
        smoketest.run(rest)
        return
    if command != "list":   # which only reads what is on disk
        machine.require()
    # The project file names the machine unless KELDER_VM does.
    cfg = config.load(primary)
    if cfg.vm and not settings.env("KELDER_VM", ""):
        settings.VM = cfg.vm
    if command in ("list", "stop", "clean", "update", "delete"):
        from . import machines
        machines.run(command, rest)
        return
    if command == "setup":
        from . import provision
        if cfg.path:
            print(f"Using {cfg.path} for machine '{settings.VM}'.")
        provision.run(cfg.packages, check_dir(primary) if mise.configured(primary) else None)
    else:
        sys.exit(run_claude(primary, extra, rest, cfg, shell=command == "shell", readonly=readonly,
                            ports=ports))
