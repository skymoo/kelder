# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Adam Mercer
"""Run kelder against tests/fake_qemu.py, which stands in for QEMU,
virtiofsd and ssh, and check what it starts, plugs in and runs, and the
environment claude would get. Needs no QEMU and no network: the guest side
runs locally with a fake claude."""
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# The programs tests/fake_qemu.py stands in for.
STAND_INS = ("qemu-system-x86_64", "qemu-img", "virtiofsd", "genisoimage", "ssh", "ssh-keygen",
             "sudo", "mount", "umount", "rmdir", "fuser", "poweroff")


def link_stand_ins(directory):
    """Put the stand-ins in directory, to go at the front of PATH."""
    for name in STAND_INS:
        (directory / name).symlink_to(ROOT / "tests/fake_qemu.py")


def stop_stand_ins(tmp):
    """End any stand-in QEMU or virtiofsd still running below tmp."""
    for pidfile in tmp.glob("run/kelder/*/qemu/qemu.pid"):
        try:
            os.kill(int(pidfile.read_text()), signal.SIGTERM)
        except (OSError, ValueError):
            pass
    subprocess.run(["pkill", "-f", "--", f"--socket-path={tmp}/"], check=False)


# Reports what it was given. `-p hold FILE` stays up until FILE exists, to
# keep a session open.
FAKE_CLAUDE = """#!/usr/bin/env bash
echo "argv: $*"
echo "cwd=$PWD"
echo "CLAUDE_CONFIG_DIR=${CLAUDE_CONFIG_DIR-unset}"
echo "ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY+set}${ANTHROPIC_API_KEY-unset}"
echo "ANTHROPIC_AUTH_TOKEN=${ANTHROPIC_AUTH_TOKEN+set}${ANTHROPIC_AUTH_TOKEN-unset}"
env | grep '^GIT_CONFIG_' | sort
echo "UV_PROJECT_ENVIRONMENT=${UV_PROJECT_ENVIRONMENT-unset}"
echo "UV_LINK_MODE=${UV_LINK_MODE-unset}"
echo "PYTHONPYCACHEPREFIX=${PYTHONPYCACHEPREFIX-unset}"
echo "PATH=$PATH"
env | grep '^MISE_' | sort
if [[ ${2-} == hold ]]; then until [[ -e $3 ]]; do sleep 0.05; done; fi
"""


class EndToEnd(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        for d in ("bin", "home", "run", "data/kelder/machines", "state", "proj", "other", "extra"):
            (self.tmp / d).mkdir(parents=True)
        self.make_machine("fake")
        link_stand_ins(self.tmp / "bin")
        for name, text in (("claude", FAKE_CLAUDE), ("mountpoint", "#!/bin/sh\nexit 0\n")):
            (self.tmp / "bin" / name).write_text(text)
            (self.tmp / "bin" / name).chmod(0o755)
        self.trace = self.tmp / "trace"
        self.trace.touch()
        self.env = {
            "PATH": f"{self.tmp}/bin:{os.environ['PATH']}",
            "PYTHONPATH": str(ROOT / "src"),
            "HOME": str(self.tmp / "home"),
            "XDG_RUNTIME_DIR": str(self.tmp / "run"),
            "XDG_DATA_HOME": str(self.tmp / "data"),
            "KELDER_VM": "fake",
            "KELDER_NO_UPDATE": "1",   # the stand-in would run the update on this machine
            "QEMU_TRACE": str(self.trace),
            # The guest side runs locally, so its state path is the host one.
            "KELDER_CLAUDE_STATE": str(self.tmp / "state"),
            "GUEST_CLAUDE_STATE": str(self.tmp / "state"),
            "GUEST_IMAGES": str(self.tmp / "guest-images"),
            # Must never reach claude.
            "ANTHROPIC_API_KEY": "fake-api-key",
            "ANTHROPIC_AUTH_TOKEN": "fake-bearer",
        }
        self.addCleanup(stop_stand_ins, self.tmp)

    def make_machine(self, name):
        """What makes kelder take the machine to exist: its disk."""
        (self.tmp / "data/kelder/machines" / name).mkdir()
        (self.tmp / "data/kelder/machines" / name / "disk.qcow2").touch()

    def command(self, *args):
        return [sys.executable, "-m", "kelder", *args]

    def run_sc(self, *args, cwd="proj", answer=None, **env):
        """Run kelder; answer is what is typed at it, if anything."""
        p = subprocess.run(self.command(*args), cwd=self.tmp / cwd, env={**self.env, **env},
                           check=False, input=answer, stdin=None if answer else subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        return p.returncode, p.stdout

    def calls(self, name=None):
        """The stand-ins' calls so far; with a name, the arguments of that program's calls."""
        entries = [json.loads(line) for line in self.trace.read_text().splitlines()]
        return entries if name is None else [e[1:] for e in entries if e[0] == name]

    def guest_commands(self):
        """What was run in the guest over ssh, one command to a line."""
        return "\n".join(call[-1] for call in self.calls("ssh"))

    def session_started(self):
        return "exec claude" in self.guest_commands()

    def machine_running(self):
        return any((self.tmp / "run").glob("kelder/*/qemu/qemu.pid"))

    def test_claude_environment_and_arguments(self):
        rc, out = self.run_sc("self", "-a", str(self.tmp / "extra"), "--", "-p", "hi")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"CLAUDE_CONFIG_DIR={self.tmp}/state", out)
        self.assertIn("ANTHROPIC_API_KEY=unset", out)
        self.assertIn("ANTHROPIC_AUTH_TOKEN=unset", out)
        self.assertIn("UV_PROJECT_ENVIRONMENT=.venv-fake", out)
        self.assertIn("UV_LINK_MODE=copy", out)
        self.assertIn(f"PYTHONPYCACHEPREFIX={self.tmp}/home/.cache/pycache", out)
        self.assertIn(f"PATH={self.tmp}/proj/.mise-fake/shims:{self.tmp}/home/.local/bin:", out)
        self.assertIn(f"MISE_DATA_DIR={self.tmp}/proj/.mise-fake", out)
        self.assertIn(f"MISE_RUSTUP_HOME={self.tmp}/proj/.mise-fake/rustup", out)
        self.assertIn(f"MISE_CARGO_HOME={self.tmp}/proj/.mise-fake/cargo", out)
        self.assertIn("MISE_CACHE_DIR=/tmp/mise-cache", out)
        self.assertIn("MISE_AUTO_INSTALL=false", out)
        self.assertIn("MISE_NOT_FOUND_AUTO_INSTALL=false", out)
        self.assertIn(f"MISE_TRUSTED_CONFIG_PATHS={self.tmp}/proj:{self.tmp}/extra", out)
        self.assertIn(f"argv: --add-dir={self.tmp}/extra -p hi", out)
        self.assertIn(f"cwd={self.tmp}/proj", out)

    def test_git_uses_a_gitignore_in_the_state_directory(self):
        (self.tmp / "state" / "gitignore").write_text(".claude/settings.local.json\n")
        rc, out = self.run_sc("hello")
        self.assertEqual(rc, 0, out)
        self.assertIn("GIT_CONFIG_COUNT=1", out.splitlines())
        self.assertIn("GIT_CONFIG_KEY_0=core.excludesFile", out.splitlines())
        self.assertIn(f"GIT_CONFIG_VALUE_0={self.tmp}/state/gitignore", out.splitlines())

    def test_a_projects_memory_folder_is_given_to_claude(self):
        (self.tmp / "proj/.kelder.toml").write_text('memory = "work"\n')
        rc, out = self.run_sc("hello")
        self.assertEqual(rc, 0, out)
        settings = json.dumps({"autoMemoryDirectory": f"{self.tmp}/state/memory/work"})
        self.assertIn(f"argv: --settings={settings} hello", out)

    def test_without_a_memory_key_claude_gets_no_settings(self):
        rc, out = self.run_sc("hello")
        self.assertEqual(rc, 0, out)
        self.assertIn("argv: hello", out.splitlines())

    def test_settings_of_your_own_are_refused_with_a_memory_folder(self):
        (self.tmp / "proj/.kelder.toml").write_text('memory = "work"\n')
        for args in (("--settings", "{}"), ("--settings={}", "hello")):
            rc, out = self.run_sc(*args)
            self.assertEqual(rc, 1, out)
            self.assertIn("--settings cannot be used with memory in "
                          f"{self.tmp}/proj/.kelder.toml", out)
        self.assertEqual(self.calls(), [])

    def test_a_session_boots_the_machine_attaches_runs_claude_and_stops_it(self):
        rc, out = self.run_sc("self", "-a", str(self.tmp / "extra"), "--", "-p", "hi")
        self.assertEqual(rc, 0, out)
        (qemu,) = self.calls("qemu-system-x86_64")
        ports = [a for a in qemu if a.startswith("pcie-root-port,")]
        self.assertEqual(len(ports), 4)   # the two directories, the state directory and the base images
        shared = [call[1:] for call in self.calls("virtiofsd")]
        self.assertEqual(shared, [[f"--shared-dir={self.tmp}/state"],
                                  [f"--shared-dir={self.tmp}/home/.cache/kelder/images", "--readonly"],
                                  [f"--shared-dir={self.tmp}/proj"], [f"--shared-dir={self.tmp}/extra"]])
        qmp = self.calls("qmp")
        self.assertEqual(qmp[:8], [
            ["chardev-add", "ch0"], ["device_add", "dev0"],   # the state directory
            ["chardev-add", "ch1"], ["device_add", "dev1"],   # the base images
            ["chardev-add", "ch2"], ["device_add", "dev2"],
            ["chardev-add", "ch3"], ["device_add", "dev3"],
        ])
        # After claude has exited, in either order.
        self.assertCountEqual([qmp[8:10], qmp[10:]], [
            [["device_del", "dev2"], ["chardev-remove", "ch2"]],
            [["device_del", "dev3"], ["chardev-remove", "ch3"]],
        ])
        self.assertIn(["-t", "virtiofs", "-o", "ro", "fs1", f"{self.tmp}/guest-images"], self.calls("mount"))
        self.assertIn(["-t", "virtiofs", "fs2", f"{self.tmp}/proj"], self.calls("mount"))
        self.assertCountEqual(self.calls("umount"), [[f"{self.tmp}/proj"], [f"{self.tmp}/extra"]])
        # The mount point is removed from the guest once its directory is detached.
        self.assertIn(["-p", "--ignore-fail-on-non-empty", f"{self.tmp}/proj"], self.calls("rmdir"))
        self.assertEqual(self.calls()[-1], ["poweroff"])
        self.assertFalse(self.machine_running())
        self.assertTrue((self.tmp / "proj").is_dir())

    def test_a_session_for_one_directory_gets_one_port_and_no_tty_here(self):
        self.run_sc("hello")
        (qemu,) = self.calls("qemu-system-x86_64")
        ports = [a for a in qemu if a.startswith("pcie-root-port,")]
        self.assertEqual(len(ports), 3)   # the one directory, the state directory and the base images
        session = [call for call in self.calls("ssh") if "exec claude" in call[-1]]
        self.assertEqual(len(session), 1)
        self.assertNotIn("-t", session[0])   # the tests have no terminal

    def test_shell_gets_the_session_without_claude(self):
        (self.tmp / "bin/claude").unlink()
        (self.tmp / "extra/.kelder.toml").write_text('memory = "shared"\n')
        (self.tmp / "state" / "gitignore").write_text(".venv-*\n")
        script = 'echo "cwd=$PWD"; echo "PATH=$PATH"; echo "UV=$UV_PROJECT_ENVIRONMENT"\n' \
                 'echo "CONFIG=$CLAUDE_CONFIG_DIR"; echo "KEY=${ANTHROPIC_API_KEY-unset}"\n' \
                 'env | grep "^GIT_CONFIG_VALUE_0="\n'
        p = subprocess.run(self.command("self", "shell", "-C", str(self.tmp / "extra")),
                           cwd=self.tmp / "proj", env=self.env, check=False, input=script,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn(f"cwd={self.tmp}/extra", p.stdout)
        self.assertIn(f"PATH={self.tmp}/extra/.mise-fake/shims:{self.tmp}/home/.local/bin:",
                      p.stdout)
        self.assertIn("UV=.venv-fake", p.stdout)
        self.assertIn(f"CONFIG={self.tmp}/state", p.stdout)
        self.assertIn("KEY=unset", p.stdout)
        self.assertIn(f"GIT_CONFIG_VALUE_0={self.tmp}/state/gitignore", p.stdout)
        self.assertNotIn("resume with:", p.stdout)
        self.assertNotIn("autoMemoryDirectory", self.guest_commands())
        self.assertIn(["-t", "virtiofs", "fs2", f"{self.tmp}/extra"], self.calls("mount"))
        self.assertFalse(self.machine_running())

    def test_shell_runs_a_command_in_the_session_and_exits_with_its_status(self):
        rc, out = self.run_sc("self", "shell", "--", "sh", "-c",
                              'echo "$1: $UV_PROJECT_ENVIRONMENT in $PWD"; exit 3', "_", "two words")
        self.assertEqual(rc, 3, out)
        self.assertIn(f"two words: .venv-fake in {self.tmp}/proj", out)
        self.assertFalse(self.machine_running())

    def test_a_read_only_directory_is_one_the_guest_cannot_write_to(self):
        rc, out = self.run_sc("self", "-R", str(self.tmp / "extra"), "--", "-p", "hi")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"--add-dir={self.tmp}/extra", out)
        shared = {call[1]: call[2:] for call in self.calls("virtiofsd")}
        self.assertEqual(shared[f"--shared-dir={self.tmp}/extra"], ["--readonly"])
        self.assertEqual(shared[f"--shared-dir={self.tmp}/proj"], [])
        self.assertIn(["-t", "virtiofs", "-o", "ro", "fs3", f"{self.tmp}/extra"], self.calls("mount"))
        rc, out = self.run_sc("self", "-R", ".")
        self.assertEqual(rc, 1, out)
        self.assertIn(f"-R {self.tmp}/proj: the primary directory cannot be read-only", out)

    def test_a_port_is_forwarded_by_the_sessions_ssh_unless_it_is_taken(self):
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            port = taken.getsockname()[1]
            rc, out = self.run_sc("self", "-P", f"{port}:80", "--", "hello")
            self.assertEqual(rc, 1, out)
            self.assertIn(f"-P: cannot listen on port {port} on this host: Address already in use", out)
            self.assertEqual(self.calls(), [])
        rc, out = self.run_sc("self", "-P", f"{port}:80", "--", "hello", KELDER_DRY_RUN="1")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"-o ExitOnForwardFailure=yes -L 127.0.0.1:{port}:localhost:80 ", out)

    def test_a_nearly_full_guest_disk_is_noted_at_boot_and_at_exit(self):
        (self.tmp / "bin/df").write_text("#!/bin/sh\necho 'Avail 1B-blocks'\necho '1610612736 21474836480'\n")
        (self.tmp / "bin/df").chmod(0o755)
        rc, out = self.run_sc("hello")
        self.assertEqual(rc, 0, out)
        low = "kelder: machine 'fake' has 1.5 GiB free of 20.0 GiB; 'kelder self clean fake' frees space\n"
        before, _, after = out.partition("argv: hello")
        self.assertIn(low, before)
        self.assertIn(low, after)

    def test_exit_status_is_claudes(self):
        (self.tmp / "bin/claude").write_text("#!/bin/sh\nexit 7\n")
        self.assertEqual(self.run_sc("hello")[0], 7)
        self.assertFalse(self.machine_running())

    def test_dry_run_prints_the_commands_and_runs_none(self):
        rc, out = self.run_sc("hello", KELDER_DRY_RUN="1")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.calls(), [])
        for command in ("+ qemu-system-x86_64 -name kelder-fake", "/virtiofsd --socket-path=",
                        "+ qmp chardev-add", "+ ssh -i ",
                        f"--shared-dir={os.path.realpath(self.tmp / 'state')}", "--readonly"):
            self.assertIn(command, out)
        self.assertNotIn("argv:", out)

    def test_a_variable_set_under_its_old_name_is_refused(self):
        rc, out = self.run_sc("hello", DRY_RUN="1")
        self.assertEqual(rc, 1)
        self.assertIn("the environment variable DRY_RUN is now KELDER_DRY_RUN", out)
        self.assertEqual(self.calls(), [])
        rc, out = self.run_sc("hello", VM="other")   # the new name is set too
        self.assertEqual(rc, 0, out)

    def test_missing_machine(self):
        (self.tmp / "data/kelder/machines/fake/disk.qcow2").unlink()
        rc, out = self.run_sc("hello")
        self.assertEqual(rc, 1)
        self.assertIn("machine 'fake' does not exist; run 'kelder self setup' first", out)
        self.assertEqual(self.calls(), [])

    def test_project_file_names_the_machine_unless_vm_is_set(self):
        self.make_machine("mine")
        (self.tmp / "proj/.kelder.toml").write_text('vm = "mine"\n')
        rc, out = self.run_sc("hello", KELDER_VM="")
        self.assertEqual(rc, 0, out)
        (qemu,) = self.calls("qemu-system-x86_64")
        self.assertEqual(qemu[qemu.index("-name") + 1], "kelder-mine")
        self.trace.write_text("")
        rc, out = self.run_sc("hello")
        self.assertEqual(rc, 0, out)
        (qemu,) = self.calls("qemu-system-x86_64")
        self.assertEqual(qemu[qemu.index("-name") + 1], "kelder-fake")

    def test_missing_project_packages_are_reported_not_installed(self):
        (self.tmp / "proj/.kelder.toml").write_text('packages = ["have", "lack"]\n')
        (self.tmp / "bin/dpkg-query").write_text(
            '#!/bin/sh\nfor p; do :; done\n[ "$p" = have ] && printf installed\n')
        (self.tmp / "bin/dpkg-query").chmod(0o755)
        rc, out = self.run_sc("hello")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"machine 'fake' lacks packages listed in {self.tmp}/proj/.kelder.toml: lack; "
                      "run 'kelder self setup' to install them", out)
        self.assertNotIn("apt-get", self.guest_commands())

    def test_missing_packages_for_every_machine_are_reported_too(self):
        user = self.tmp / "home/.config/kelder/config.toml"
        user.parent.mkdir(parents=True)
        user.write_text('packages = ["lack"]\n')
        rc, out = self.run_sc("hello")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"machine 'fake' lacks packages listed in {user}: lack; "
                      "run 'kelder self setup' to install them", out)

    def test_missing_mise_tools_are_reported_not_installed(self):
        (self.tmp / "proj/mise.toml").write_text('[tools]\njq = "1.7.1"\nzig = "0.15"\n')
        (self.tmp / "bin/mise").write_text(
            '#!/bin/sh\necho "$PWD $MISE_TRUSTED_CONFIG_PATHS $MISE_DATA_DIR $*" >"$HOME/mise-call"\n'
            f'echo "zig  0.15 (missing)  {self.tmp}/proj/mise.toml  0.15"\n')
        (self.tmp / "bin/mise").chmod(0o755)
        rc, out = self.run_sc("hello")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"tools listed in {self.tmp}/proj's mise config are not installed for machine "
                      "'fake': zig@0.15; run 'kelder self setup' to install them", out)
        self.assertEqual((self.tmp / "home/mise-call").read_text(),
                         f"{self.tmp}/proj {self.tmp}/proj {self.tmp}/proj/.mise-fake "
                         "ls --missing --current --no-header\n")

    def test_a_project_without_a_mise_config_is_not_checked(self):
        rc, out = self.run_sc("hello")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("mise ls", self.guest_commands())

    def test_invalid_project_file_stops_the_session(self):
        (self.tmp / "proj/.kelder.toml").write_text('vm = "-x"\n')
        rc, out = self.run_sc("hello")
        self.assertEqual(rc, 1)
        self.assertIn("vm must be a machine name", out)
        self.assertEqual(self.calls(), [])

    def hold_a_session(self, release):
        """Start a session that stays up until the file release exists."""
        first = subprocess.Popen(self.command("-p", "hold", str(release)), cwd=self.tmp / "proj",
                                 env=self.env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(first.kill)
        deadline = time.monotonic() + 20
        while not self.session_started():
            self.assertLess(time.monotonic(), deadline, "the session never started")
            time.sleep(0.05)
        return first

    def test_concurrent_sessions(self):
        release = self.tmp / "release"
        first = self.hold_a_session(release)

        rc, out = self.run_sc("hello", cwd="other")
        self.assertEqual(rc, 1)
        self.assertIn(f"another kelder session is using {self.tmp}/proj", out)
        self.assertNotIn("argv:", out)

        rc, out = self.run_sc("hello")
        self.assertEqual(rc, 0, out)
        self.assertIn("argv: hello", out)
        self.assertEqual(len(self.calls("qemu-system-x86_64")), 1)   # the same machine
        self.assertNotIn(["device_del", "dev2"], self.calls("qmp"))
        self.assertTrue(self.machine_running())

        release.touch()
        self.assertEqual(first.wait(timeout=20), 0)
        self.assertIn(["device_del", "dev2"], self.calls("qmp"))
        self.assertFalse(self.machine_running())

    def test_list_shows_each_machine_and_what_a_session_has_attached(self):
        self.make_machine("spare")
        (self.tmp / "data/kelder/machines/spare/updated").write_text("86400\n")
        updated = time.strftime("%Y-%m-%d %H:%M", time.localtime(86400)).split()
        rc, out = self.run_sc("self", "list")
        self.assertEqual(rc, 0, out)
        self.assertEqual([line.split() for line in out.splitlines()], [
            ["NAME", "STATE", "DISK", "STARTED", "UPDATED", "ATTACHED"],
            ["fake", "stopped", "0.0", "GiB", "-", "-", "-"],
            ["spare", "stopped", "0.0", "GiB", "-", *updated, "-"],
        ])
        self.assertEqual(self.calls(), [])   # it only reads what is on disk

        release = self.tmp / "release"
        first = self.hold_a_session(release)
        rc, out = self.run_sc("self", "list")
        started = time.strftime("%Y-%m-%d", time.localtime())   # this session booted it
        (row,) = [line.split() for line in out.splitlines() if line.startswith("fake ")]
        self.assertEqual(row[:5] + row[6:], ["fake", "running", "0.0", "GiB", started, "-", f"{self.tmp}/proj"])
        release.touch()
        self.assertEqual(first.wait(timeout=20), 0)
        rc, out = self.run_sc("self", "list")   # a stopped machine keeps the time
        self.assertIn(["fake", "stopped", "0.0", "GiB", *row[4:6], "-", "-"],
                      [line.split() for line in out.splitlines()])

    def test_list_without_machines_says_how_to_make_one(self):
        (self.tmp / "data/kelder/machines/fake/disk.qcow2").unlink()
        rc, out = self.run_sc("self", "list")
        self.assertEqual(rc, 0, out)
        self.assertIn("No machines; 'kelder self setup' creates one.", out)

    def test_stop_and_delete_are_refused_while_a_session_uses_the_machine(self):
        release = self.tmp / "release"
        first = self.hold_a_session(release)
        for command in (("self", "stop"), ("self", "stop", "fake"), ("self", "clean"),
                        ("self", "clean", "fake"), ("self", "delete", "fake")):
            rc, out = self.run_sc(*command, cwd="other")
            self.assertEqual(rc, 1, out)
            self.assertIn(f"machine 'fake' is in use: a session has {self.tmp}/proj attached", out)
        self.assertTrue(self.machine_running())
        self.assertTrue((self.tmp / "data/kelder/machines/fake").is_dir())
        release.touch()
        self.assertEqual(first.wait(timeout=20), 0)

    def leave_the_machine_running(self):
        """What a session that is killed leaves: the machine up, its directory attached."""
        first = self.hold_a_session(self.tmp / "never")
        first.kill()
        first.wait(timeout=20)
        (self.tmp / "never").touch()   # lets the orphaned fake claude finish
        self.assertTrue(self.machine_running())

    def test_stop_stops_a_machine_no_session_is_using(self):
        self.leave_the_machine_running()
        rc, out = self.run_sc("self", "stop")
        self.assertEqual(rc, 0, out)
        self.assertIn("kelder: stopping machine 'fake'...", out)
        self.assertEqual(self.calls()[-1], ["poweroff"])
        self.assertFalse(self.machine_running())
        rc, out = self.run_sc("self", "stop")
        self.assertEqual(rc, 0, out)
        self.assertIn("Machine 'fake' is not running.", out)

    def test_delete_asks_and_leaves_the_machine_without_a_yes(self):
        self.leave_the_machine_running()
        for answer in (None, "\n", "n\n", "maybe\n"):
            rc, out = self.run_sc("self", "delete", "fake", cwd="other", answer=answer)
            self.assertEqual(rc, 1, out)
            self.assertIn("Delete machine 'fake' (running, 0.0 GiB on disk)? [y/N]", out)
            self.assertIn("Machine 'fake' was not deleted.", out)
        self.assertTrue(self.machine_running())
        self.assertTrue((self.tmp / "data/kelder/machines/fake").is_dir())

    def test_delete_stops_the_machine_and_removes_it(self):
        self.leave_the_machine_running()
        rc, out = self.run_sc("self", "delete", "fake", cwd="other", answer="y\n")
        self.assertEqual(rc, 0, out)
        self.assertIn("Deleted machine 'fake'.", out)
        self.assertFalse(self.machine_running())
        self.assertFalse((self.tmp / "data/kelder/machines/fake").exists())
        self.assertFalse((self.tmp / "run/kelder/fake").exists())
        rc, out = self.run_sc("self", "list")
        self.assertIn("No machines", out)

    def test_stop_and_delete_want_a_machine_that_exists(self):
        for command in (("self", "stop", "nosuch"), ("self", "clean", "nosuch"), ("self", "update", "nosuch"),
                        ("self", "delete", "nosuch")):
            rc, out = self.run_sc(*command)
            self.assertEqual(rc, 1, out)
            self.assertIn("machine 'nosuch' does not exist; see 'kelder self list'", out)
        for command, usage in ((("self", "delete"), "usage: kelder self delete NAME"),
                               (("self", "delete", "a", "b"), "usage: kelder self delete NAME"),
                               (("self", "stop", "a", "b"), "usage: kelder self stop [NAME]"),
                               (("self", "clean", "a", "b"), "usage: kelder self clean [-n] [NAME]"),
                               (("self", "clean", "-n", "a", "b"), "usage: kelder self clean [-n] [NAME]"),
                               (("self", "update", "a", "b"), "usage: kelder self update [NAME]"),
                               (("self", "list", "a"), "usage: kelder self list")):
            rc, out = self.run_sc(*command)
            self.assertEqual(rc, 1, out)
            self.assertIn(usage, out)
        rc, out = self.run_sc("self", "delete", "../fake")
        self.assertEqual(rc, 1, out)
        self.assertIn("not a machine name: ../fake", out)
        self.assertTrue((self.tmp / "data/kelder/machines/fake").is_dir())

    def test_sigterm_still_cleans_up(self):
        first = self.hold_a_session(self.tmp / "never")
        first.terminate()
        self.assertEqual(first.wait(timeout=20), 143)
        self.assertEqual(self.calls()[-1], ["poweroff"])
        self.assertFalse(self.machine_running())
        (self.tmp / "never").touch()   # lets the orphaned fake claude finish


if __name__ == "__main__":
    unittest.main()
