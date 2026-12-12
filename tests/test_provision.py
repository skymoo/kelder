# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Adam Mercer
"""`self setup` and `self smoketest` against tests/fake_qemu.py, which
records the calls and runs nothing in a guest."""
import base64
import contextlib
import functools
import io
import json
import os
import shlex
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from test_end_to_end import link_stand_ins, stop_stand_ins

from kelder import machines, mise, provision, qemu, session, settings, smoketest


class Provision(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        for d in ("home/proj", "bin", "run"):
            (self.tmp / d).mkdir(parents=True)
        link_stand_ins(self.tmp / "bin")
        (self.tmp / "image.qcow2").touch()
        self.trace = self.tmp / "trace"
        for patch in (
            mock.patch.multiple(
                settings, VM="fake", HOME=str(self.tmp / "home"), DRY_RUN=False,
                CLAUDE_STATE=str(self.tmp / "state"), GUEST_CLAUDE_STATE="/var/lib/kelder"),
            mock.patch.dict(os.environ, {
                "PATH": f"{self.tmp}/bin:{os.environ['PATH']}",
                "QEMU_TRACE": str(self.trace), "FAKE_QEMU_NOEXEC": "1",
                "XDG_RUNTIME_DIR": str(self.tmp / "run"), "XDG_DATA_HOME": str(self.tmp / "data"),
                "XDG_CACHE_HOME": str(self.tmp / "cache")}),
            mock.patch.object(provision, "host_checks"),
            mock.patch.object(provision, "host_timezone", return_value="Europe/London"),
            mock.patch.object(qemu, "pull", return_value=self.tmp / "image.qcow2"),   # no download
        ):
            patch.start()
            self.addCleanup(patch.stop)
        os.environ.pop("KELDER_VM", None)
        self.addCleanup(stop_stand_ins, self.tmp)   # whatever a failed test leaves running

    def machine_dir(self, name="fake"):
        return self.tmp / "data/kelder/machines" / name

    def machine_running(self):
        return any((self.tmp / "run").glob("kelder/*/qemu/qemu.pid"))

    def calls(self, name=None):
        """The stand-ins' calls so far; with a name, the arguments of that program's calls."""
        entries = [json.loads(line) for line in self.trace.read_text().splitlines()]
        return entries if name is None else [e[1:] for e in entries if e[0] == name]

    def run_quietly(self, fn):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            fn()
        return out.getvalue()

    def guest_commands(self):
        """What was run in the guest over ssh, each as its list of arguments."""
        return [shlex.split(call[-1]) for call in self.calls("ssh")]

    def test_setup_creates_and_provisions_a_new_machine(self):
        out = self.run_quietly(provision.run)
        self.assertIn("Creating machine 'fake'...", out)
        self.assertIn("Setup done.", out)
        self.assertEqual(oct((self.tmp / "state").stat().st_mode & 0o777), "0o700")
        for name in ("disk.qcow2", "id_ed25519", "user-data", "meta-data"):
            self.assertTrue((self.machine_dir() / name).exists(), name)
        self.assertEqual(oct(self.machine_dir().stat().st_mode & 0o777), "0o700")
        (resize,) = self.calls("qemu-img")
        self.assertEqual(resize[0], "resize")
        (machine,) = self.calls("qemu-system-x86_64")
        ports = [a for a in machine if a.startswith("pcie-root-port,")]
        self.assertEqual(len(ports), qemu.SLOTS + 2)   # nothing said how many directories
        shared = [a for call in self.calls("virtiofsd") for a in call if a.startswith("--shared-dir=")]
        self.assertEqual(shared, [f"--shared-dir={self.tmp}/state",
                                  f"--shared-dir={self.tmp}/cache/kelder/images"])
        commands = self.guest_commands()
        apt = next(c for c in commands if c[2:3] == [provision.APT])
        self.assertEqual(apt[:2], ["bash", "-c"])   # the fake guest is root: no sudo
        self.assertEqual(apt[4:], provision.PACKAGES)
        self.assertIn("mise", provision.PACKAGES)
        self.assertLess(commands.index(["bash", "-c", mise.ENABLE_REPO]), commands.index(apt))
        self.assertNotIn(mise.INSTALL, [c[2] for c in commands if len(c) > 2])   # no project given
        self.assertIn(["bash", "-c", provision.UV], commands)
        self.assertIn(["bash", "-c", provision.UPDATE_CLAUDE], commands)
        self.assertIn(["bash", "-c", provision.WRITE_STAMP, "_", provision.STAMP], commands)
        self.assertLess(commands.index(["bash", "-c", provision.UV]),
                        commands.index(["bash", "-c", provision.WRITE_STAMP, "_", provision.STAMP]))
        (write,) = (c for c in commands if c[2:3] == [provision.WRITE_FILES])
        self.assertEqual(dict(zip(write[5::3], write[6::3], strict=True)), {
            "/usr/local/bin/testvm": "755",
            "/usr/local/bin/smoketest": "755",
        })
        self.assertIn(["bash", "-c", provision.SET_TIMEZONE, "_", "Europe/London"], commands)
        self.assertIn(["git", "config", "--global", "--replace-all", "safe.directory", "*"], commands)
        # podman's packages are in before the user's bus is started, and that before podman runs.
        bus = commands.index(["bash", "-c", provision.START_USER_BUS])
        self.assertLess(commands.index(apt), bus)
        self.assertLess(bus, commands.index(["podman", "info"]))
        # Setup started the machine, so it stops it again.
        self.assertIn("kelder: stopping machine 'fake'...", out)
        self.assertEqual(commands[-1][-1], "poweroff")
        self.assertFalse(self.machine_running())

    def test_setup_installs_a_projects_extra_packages(self):
        out = self.run_quietly(lambda: provision.run(["ansible-lint", "ldap-utils"]))
        self.assertIn("Extra packages for this project: ansible-lint ldap-utils", out)
        apt = next(c for c in self.guest_commands() if c[2:3] == [provision.APT])
        self.assertEqual(apt[4:], [*provision.PACKAGES, "ansible-lint", "ldap-utils"])

    def test_setup_installs_the_tools_a_projects_mise_config_lists(self):
        proj = str(self.tmp / "home/proj")
        out = self.run_quietly(lambda: provision.run(project=proj))
        self.assertLess(out.index(f"Installing the tools listed in {proj}'s mise config..."),
                        out.index("Setup done."))
        commands = self.guest_commands()
        install = commands.index(["bash", "-c", mise.INSTALL, "_", proj, f"{proj}/.mise-{settings.VM}"])
        attach = next(i for i, c in enumerate(commands) if c[-1] == proj and "mount -t virtiofs" in c[-3])
        detach = next(i for i, c in enumerate(commands) if c[-2:] == ["umount", proj])
        self.assertLess(attach, install)
        self.assertLess(install, detach)

    def test_setup_leaves_a_machine_it_found_running(self):
        self.machine_dir().mkdir(parents=True)
        (self.machine_dir() / "disk.qcow2").touch()
        self.run_quietly(qemu.start)
        out = self.run_quietly(provision.run)
        self.assertNotIn("stopping machine", out)
        self.assertEqual(len(self.calls("qemu-system-x86_64")), 1)
        self.assertTrue(self.machine_running())

    def test_setup_reuses_an_existing_machine(self):
        self.machine_dir().mkdir(parents=True)
        (self.machine_dir() / "disk.qcow2").touch()
        out = self.run_quietly(provision.run)
        self.assertIn("Machine 'fake' exists; reusing it.", out)
        self.assertNotIn("Creating machine", out)
        self.assertEqual(self.calls("qemu-img"), [])
        self.assertFalse((self.machine_dir() / "id_ed25519").exists())

    def test_clean_frees_space_in_a_stopped_machine_and_stops_it_again(self):
        self.machine_dir().mkdir(parents=True)
        (self.machine_dir() / "disk.qcow2").touch()
        out = self.run_quietly(functools.partial(machines.clean, "fake"))
        self.assertIn("kelder: cleaning machine 'fake'...", out)
        steps = [["podman", "image", "prune", "-a", "-f"], ["apt-get", "clean"],   # the fake guest is root
                 ["bash", "-c", provision.OLD_CLAUDE, "_", "remove"], ["bash", "-c", provision.PRUNE_UV],
                 ["fstrim", "/"]]
        commands = self.guest_commands()
        self.assertEqual([c for c in commands if c in steps], steps)
        self.assertIn("Cleaned machine 'fake', freeing 0.0 GiB:", out)   # the fake guest gives no sizes
        self.assertIn("kelder: stopping machine 'fake'...", out)
        self.assertEqual(commands[-1][-1], "poweroff")
        self.assertFalse(self.machine_running())

    def test_clean_n_removes_nothing_and_runs_while_a_session_uses_the_machine(self):
        self.machine_dir().mkdir(parents=True)
        (self.machine_dir() / "disk.qcow2").touch()
        with mock.patch.object(session, "used", return_value=["/proj"]):
            out = self.run_quietly(functools.partial(machines.clean, "fake", dry=True))
            self.assertIn("Cleaning machine 'fake' would free at least 0.0 GiB:", out)
            commands = self.guest_commands()
            for removal in (["podman", "image", "prune", "-a", "-f"], ["apt-get", "clean"], ["fstrim", "/"],
                            ["bash", "-c", provision.PRUNE_UV], ["bash", "-c", provision.OLD_CLAUDE, "_", "remove"]):
                self.assertNotIn(removal, commands)
            self.assertIn(["bash", "-c", provision.OLD_CLAUDE, "_", "list"], commands)
            self.assertFalse(self.machine_running())   # it had to start the machine
            with self.assertRaises(SystemExit):        # the real thing is refused
                out = self.run_quietly(functools.partial(machines.clean, "fake"))

    def test_update_updates_a_stopped_machine_and_stops_it_again(self):
        self.machine_dir().mkdir(parents=True)
        (self.machine_dir() / "disk.qcow2").touch()
        out = self.run_quietly(functools.partial(machines.update, "fake"))
        self.assertIn("kelder: updating machine 'fake'...", out)
        commands = self.guest_commands()
        self.assertIn(["bash", "-c", provision.APT, "_", *provision.PACKAGES], commands)
        self.assertIn(provision.WRITE_FILES, [c[2] for c in commands if len(c) > 2])
        self.assertIn("Updated machine 'fake'.", out)
        self.assertIn("kelder: stopping machine 'fake'...", out)
        self.assertEqual(commands[-1][-1], "poweroff")
        self.assertFalse(self.machine_running())

    def test_update_runs_while_a_session_uses_the_machine_and_leaves_it_running(self):
        self.machine_dir().mkdir(parents=True)
        (self.machine_dir() / "disk.qcow2").touch()
        self.run_quietly(qemu.start)
        with mock.patch.object(session, "used", return_value=["/proj"]):
            out = self.run_quietly(functools.partial(machines.update, "fake"))
        self.assertIn(["bash", "-c", provision.APT, "_", *provision.PACKAGES], self.guest_commands())
        self.assertIn("Updated machine 'fake'.", out)
        self.assertNotIn("stopping machine", out)
        self.assertTrue(self.machine_running())

    def canned_guest(self):
        """A guest for clean with two unused images, one more of root's,
        apt's packages and two old Claude versions, where `apt-get clean`
        fails. Its sessions are not root's."""
        answers = {
            ("podman", "images"): json.dumps([
                {"Id": "a" * 64, "Names": ["quay.io/one:1"], "Containers": 0},
                {"Id": "b" * 64, "Names": None, "Containers": 0},
                {"Id": "c" * 64, "Names": ["quay.io/used:1"], "Containers": 1}]),
            ("podman", "system"): json.dumps([{"Type": "Images", "RawReclaimable": 3 << 30},
                                              {"Type": "Containers", "RawReclaimable": 0}]),
            ("bash", "-c", provision.OLD_CLAUDE, "_", "list"): f"{1 << 30} 2.1.337\n{1 << 29} 2.1.339\n",
            ("id", "-u"): "1000\n",
            ("sudo", "podman", "images"): json.dumps([{"Id": "d" * 64, "Names": ["quay.io/root:1"], "Containers": 0}]),
            ("sudo", "podman", "system"): json.dumps([{"Type": "Images", "RawReclaimable": 1 << 30}]),
            ("sudo", "du"): f"{1 << 29}\t/var/cache/apt/archives\n",
        }
        # The disk's use before a clean, then as each step leaves it.
        usage = iter(f"Used\n{n << 29}\n" for n in (20, 14, 12, 12, 9, 8))

        def guest(*cmd, capture=None):
            if cmd[0] == "df":
                return 0, next(usage)
            if cmd == ("sudo", "apt-get", "clean"):
                return 100, "Reading...\nE: could not get lock\n"
            return 0, next((answers[key] for key in (cmd, cmd[:3], cmd[:2]) if key in answers), "")

        return mock.patch.object(machines.machine, "guest", guest), mock.patch.object(provision, "guest", guest)

    def test_clean_n_says_what_would_go_and_how_much(self):
        machine_guest, provision_guest = self.canned_guest()
        with machine_guest, provision_guest:
            out = self.run_quietly(lambda: machines.show_rows("Would free at least", machines.plan()))
        self.assertEqual(out.splitlines(), [
            "Would free at least 6.0 GiB:",
            "    3.0 GiB  container images no container uses: quay.io/one:1 bbbbbbbbbbbb",
            "    1.0 GiB  root's container images no container uses: quay.io/root:1",
            "    0.5 GiB  apt's downloaded packages",
            "    1.5 GiB  old Claude Code versions: 2.1.337 2.1.339",
        ])

    def test_clean_says_what_each_step_freed_and_reports_one_that_failed(self):
        machine_guest, provision_guest = self.canned_guest()
        ok = []
        with machine_guest, provision_guest:
            out = self.run_quietly(lambda: ok.append(machines.remove("fake")))
        self.assertEqual(ok, [False])
        self.assertEqual(out.splitlines(), [
            "kelder: cleaning machine 'fake'...",
            "warning: could not remove apt's downloaded packages: E: could not get lock",
            "Cleaned machine 'fake', freeing 6.0 GiB:",
            "    3.0 GiB  container images no container uses: quay.io/one:1 bbbbbbbbbbbb",
            "    1.0 GiB  root's container images no container uses: quay.io/root:1",
            "    0.0 GiB  apt's downloaded packages",
            "    1.5 GiB  old Claude Code versions: 2.1.337 2.1.339",
            "    0.5 GiB  uv's unused cache entries",
        ])

    def test_clean_lists_or_removes_every_claude_version_but_the_one_in_use(self):
        home = self.tmp / "home"
        versions = home / ".local/share/claude/versions"
        versions.mkdir(parents=True)
        (home / ".local/bin").mkdir(parents=True)

        def old(action):
            for version in ("1.0", "1.1", "1.2"):
                (versions / version).write_text(version)
            p = subprocess.run(["bash", "-c", provision.OLD_CLAUDE, "_", action], check=True, text=True,
                               stdout=subprocess.PIPE, env={"HOME": str(home), "PATH": "/usr/bin:/bin"})
            return p.stdout, sorted(p.name for p in versions.iterdir())

        self.assertEqual(old("remove"), ("", ["1.0", "1.1", "1.2"]))   # no claude command: nothing to go by
        (home / ".local/bin/claude").symlink_to(versions / "1.1")
        self.assertEqual(old("list"), ("3 1.0\n3 1.2\n", ["1.0", "1.1", "1.2"]))
        removed = "Removed old Claude Code version 1.0\nRemoved old Claude Code version 1.2\n"
        self.assertEqual(old("remove"), (removed, ["1.1"]))

    def test_guest_files_are_written_and_named_only_when_they_change(self):
        dest = self.tmp / "guest/bin/tool"

        def write(content):
            data = base64.b64encode(content).decode()
            p = subprocess.run(["bash", "-c", provision.WRITE_FILES, "_", data, str(dest), "755"],
                               check=True, text=True, stdout=subprocess.PIPE)
            return p.stdout, dest.read_bytes(), oct(dest.stat().st_mode & 0o777)

        self.assertEqual(write(b"one\n"), (f"Installed {dest}\n", b"one\n", "0o755"))
        self.assertEqual(write(b"one\n"), ("", b"one\n", "0o755"))
        self.assertEqual(write(b"two\n"), (f"Updated {dest}\n", b"two\n", "0o755"))
        dest.chmod(0o644)   # the content is right, the mode is not
        self.assertEqual(write(b"two\n"), (f"Updated {dest}\n", b"two\n", "0o755"))

    def test_smoketest_refuses_the_main_machine(self):
        with mock.patch.dict(os.environ, {"KELDER_VM": "kelder"}), self.assertRaises(SystemExit):
            self.run_quietly(smoketest.run)
        self.assertFalse(self.trace.exists())

    def test_smoketest_takes_no_arguments(self):
        with self.assertRaises(SystemExit):
            self.run_quietly(functools.partial(smoketest.run, ["--bogus"]))
        self.assertFalse(self.trace.exists())

    def test_smoketest_uses_a_throwaway_machine_and_deletes_it(self):
        proj = str(self.tmp / "home/proj")
        with _chdir(proj):
            out = self.run_quietly(smoketest.run)
        self.assertEqual(settings.VM, "kelder-test")
        (machine,) = self.calls("qemu-system-x86_64")
        self.assertEqual(machine[machine.index("-name") + 1], "kelder-kelder-test")
        commands = self.guest_commands()
        attach = next(i for i, c in enumerate(commands) if c[-1] == proj and "mount -t virtiofs" in c[-3])
        self.assertLess(attach, commands.index(["bash", "-lc", 'smoketest "$1"', "_", proj]))
        self.assertIn("All checks passed; deleted machine 'kelder-test'.", out)
        self.assertEqual(commands[-1][-1], "poweroff")
        self.assertFalse(self.machine_dir("kelder-test").exists())
        self.assertFalse(any((self.tmp / "run").glob("kelder/*/qemu/qemu.pid")))


class UpdateIfStale(unittest.TestCase):
    """The weekly update, with the guest replaced by canned answers."""

    def setUp(self):
        self.stamp = ""        # what the guest's stamp file holds
        self.update_rc = 0
        self.uv_rc = 0
        self.files_rc = 0
        self.files_out = ""    # what the guest says of the helper scripts it wrote
        self.disk = (16 << 30, 20 << 30)   # the bytes free on the guest's disk, and its size
        self.ran = []        # the update steps the guest was asked to run
        self.unused_images = 0   # the bytes of container images no container uses
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.record = Path(tmp.name) / "kelder/machines/fake/updated"   # the host's copy
        self.record.parent.mkdir(parents=True)
        for patch in (
            mock.patch.multiple(settings, VM="fake", DRY_RUN=False),
            mock.patch.object(provision, "guest", side_effect=self.guest),
            mock.patch.dict(os.environ, {"XDG_DATA_HOME": tmp.name}),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        os.environ.pop("KELDER_NO_UPDATE", None)

    def guest(self, *cmd, capture=None):
        if cmd[:2] == ("id", "-u"):
            return 0, "0\n"
        if cmd[0] == "podman":
            return 0, json.dumps([{"Id": "a" * 64, "Names": ["quay.io/one:1"], "Containers": 0}] if cmd[1] == "images"
                                 else [{"Type": "Images", "RawReclaimable": self.unused_images}])
        if cmd[0] == "df":
            return (0, "      Avail   1B-blocks\n{} {}\n".format(*self.disk)) if self.disk else (1, "")
        if cmd[2] == provision.READ_STAMP:
            return (0, self.stamp + "\n") if self.stamp else (1, "")
        step = {mise.ENABLE_REPO: "repo", provision.APT: "apt", provision.UV: "uv",
                provision.UPDATE_CLAUDE: "claude", provision.OLD_CLAUDE: "versions", provision.PRUNE_UV: "cache",
                provision.WRITE_STAMP: "stamp", provision.WRITE_FILES: "files"}[cmd[2]]
        self.ran.append(step)
        if step == "apt":
            self.apt_packages = list(cmd[4:])
            return self.update_rc, "line one\nE: something broke\n"
        if step == "uv":
            return self.uv_rc, "error: uv could not update\n"
        if step == "files":
            return self.files_rc, self.files_out
        return 0, ""

    def run_it(self, what=provision.update_if_stale):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            what()
        return err.getvalue()

    def days_ago(self, days):
        self.stamp = str(int(time.time() - days * 86400))

    def test_recent_update_is_left_alone(self):
        self.days_ago(6.9)
        self.assertEqual(self.run_it(), "")
        self.assertEqual(self.ran, [])
        self.assertEqual(self.record.read_text().strip(), self.stamp)   # the host learns the guest's

    def test_stale_machine_is_updated(self):
        self.days_ago(9.5)
        self.assertIn("updating machine 'fake' (last updated 9 days ago)...", self.run_it())
        self.assertEqual(self.ran, ["repo", "apt", "files", "uv", "claude", "versions", "cache", "stamp"])
        self.assertAlmostEqual(int(self.record.read_text()), time.time(), delta=60)
        self.assertEqual(self.apt_packages, provision.PACKAGES)   # never a project's extras

    def test_an_update_mentions_unused_container_images_once_they_are_large(self):
        self.unused_images = (1 << 30) - 1
        self.assertNotIn("container images", self.run_it())
        self.unused_images = 3 << 29
        self.assertIn("kelder: machine 'fake' has 1.5 GiB of container images no container uses; "
                      "'kelder self clean fake' removes them", self.run_it())
        self.update_rc = 100   # a failed update says only that
        self.assertNotIn("container images", self.run_it())

    def test_machine_with_no_record_is_updated(self):
        self.assertIn("(no record of an update)", self.run_it())
        self.assertEqual(self.ran, ["repo", "apt", "files", "uv", "claude", "versions", "cache", "stamp"])

    def test_failed_update_is_reported_and_does_not_stop_the_session(self):
        self.update_rc = 100
        err = self.run_it()
        self.assertIn("update failed (exit 100); starting the session anyway", err)
        self.assertIn("E: something broke", err)
        self.assertEqual(self.ran, ["repo", "apt"])

    def test_failed_uv_update_leaves_the_time_unrecorded(self):
        self.uv_rc = 2
        err = self.run_it()
        self.assertIn("update failed (exit 2)", err)
        self.assertIn("uv could not update", err)
        self.assertEqual(self.ran, ["repo", "apt", "files", "uv"])

    def test_no_update_and_dry_run_skip_it(self):
        with mock.patch.dict(os.environ, {"KELDER_NO_UPDATE": "1"}):
            self.assertEqual(self.run_it(), "")
        with mock.patch.object(settings, "DRY_RUN", True):
            self.assertEqual(self.run_it(), "")
        self.assertEqual(self.ran, [])

    def test_boot_checks_the_guest_files_even_with_no_update(self):
        self.days_ago(1)
        self.files_out = "Updated /usr/local/bin/testvm\n"
        with mock.patch.dict(os.environ, {"KELDER_NO_UPDATE": "1"}):
            err = self.run_it(provision.on_boot)
        self.assertIn("updated /usr/local/bin/testvm in machine 'fake'", err)
        self.assertEqual(self.ran, ["files"])

    def test_boot_goes_on_when_the_guest_files_cannot_be_checked(self):
        self.days_ago(9.5)
        self.files_rc, self.files_out = 1, "install: cannot create\n"
        err = self.run_it(provision.on_boot)
        self.assertIn("could not check the helper scripts in machine 'fake' (exit 1)", err)
        self.assertIn("install: cannot create", err)
        self.assertEqual(self.ran[:3], ["files", "repo", "apt"])   # the update is still tried

    def test_boot_says_when_the_guest_disk_is_nearly_full(self):
        self.days_ago(1)
        self.assertEqual(self.run_it(provision.on_boot), "")   # 16 GiB free of 20
        self.disk = (3 << 29, 20 << 30)
        with mock.patch.dict(os.environ, {"KELDER_NO_UPDATE": "1"}):
            err = self.run_it(provision.on_boot)
        self.assertIn("machine 'fake' has 1.5 GiB free of 20.0 GiB; 'kelder self clean fake' frees space", err)
        self.disk = None   # the guest gave no figures
        self.assertEqual(self.run_it(provision.on_boot), "")

    def test_boot_in_a_dry_run_checks_nothing(self):
        with mock.patch.object(settings, "DRY_RUN", True):
            self.assertEqual(self.run_it(provision.on_boot), "")
        self.assertEqual(self.ran, [])


@contextlib.contextmanager
def _chdir(path):
    old = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(old)


if __name__ == "__main__":
    unittest.main()
