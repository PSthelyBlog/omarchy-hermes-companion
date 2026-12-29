"""sandbox.Sandbox: a helper's commands reach no other machine and none of the session's services,
and can't plant anything in the home folder's hidden files, except a command the user said yes to,
once, which starts from a clean shell.

HelperCommands runs the real wrappers (util-linux unshare) on stand-ins for Hermes's shell lookup,
in a made-up home folder; ThroughHermes runs them under Hermes's own terminal backend. Both are
skipped where unprivileged user namespaces are unavailable; there the daemon refuses helpers (see
Unavailable)."""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "daemon"))

import sandbox  # noqa: E402


def _user_namespaces() -> bool:
    unshare = shutil.which("unshare")
    if not (sys.platform.startswith("linux") and unshare):
        return False
    probe = subprocess.run([unshare, "--user", "--map-root-user", "--net", "--mount", "--", "true"], capture_output=True)
    return probe.returncode == 0


def _make_home(home: Path):
    """A home folder like a user's: dotfiles (one linked into a dotfiles folder, one folder too),
    caches, Hermes's terminal folder, a project, and a bin folder on the PATH."""
    for folder in (".config/app", ".cache", ".hermes/cache/scratch", "Work/app", "dotfiles/nvim", "bin"):
        (home / folder).mkdir(parents=True)
    (home / ".bashrc").write_text("# rc\n")
    (home / ".config/app/settings").write_text("x\n")
    (home / "dotfiles/profile").write_text("# profile\n")
    (home / "dotfiles/nvim/init.lua").write_text("-- init\n")
    (home / ".profile").symlink_to(home / "dotfiles/profile")
    (home / ".config/nvim").symlink_to(home / "dotfiles/nvim")
    (home / "Work/app/main.py").write_text("print(1)\n")


class SandboxTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        _make_home(self.home)
        run_dir = Path(tmp.name) / "hermes-companion"
        bash = shutil.which("bash") or "/bin/bash"
        self.local = types.ModuleType("tools.environments.local")
        self.local._find_bash = self.local._find_shell = lambda: bash
        self.registry = types.ModuleType("tools.process_registry")
        self.registry._find_shell = self.local._find_shell
        tools = types.ModuleType("tools")
        tools.process_registry = self.registry
        environments = types.ModuleType("tools.environments")
        environments.local = self.local
        tools.environments = environments
        scratch = str(self.home / ".hermes/cache/scratch")
        for patcher in (mock.patch.object(sandbox, "RUN_DIR", run_dir), mock.patch.object(sandbox, "PERMITS", run_dir / "net"),
                        mock.patch.dict(os.environ, {"HOME": str(self.home), "PATH": f"{self.home}/bin:{os.environ['PATH']}"}),
                        # Hermes keeps its terminal's files in ~/.hermes/cache/scratch (its TMPDIR)
                        mock.patch.object(sandbox, "_terminal_temp_dir", lambda: scratch),
                        mock.patch.dict(sys.modules, {"tools": tools, "tools.environments": environments,
                                                      "tools.environments.local": self.local,
                                                      "tools.process_registry": self.registry})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.box = sandbox.Sandbox()


@unittest.skipUnless(_user_namespaces(), "needs unprivileged user namespaces")
class HelperCommands(SandboxTest):
    def setUp(self):
        super().setUp()
        self.assertTrue(self.box.install(), self.box.reason)
        # A service listening on this machine's loopback: outside the sandbox, as any other machine is.
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen()
        self.addCleanup(server.close)
        self.port = server.getsockname()[1]

        def serve():
            try:
                while True:
                    server.accept()[0].close()
            except OSError:
                pass
        threading.Thread(target=serve, daemon=True).start()

    def run_in(self, command: str, shell=None) -> subprocess.CompletedProcess:
        return subprocess.run([shell or self.local._find_bash(), "-c", command], capture_output=True, text=True, timeout=30)

    def connect(self) -> str:
        return f"(exec 3<>/dev/tcp/127.0.0.1/{self.port}) 2>/dev/null && echo connected || echo blocked"

    def test_hermess_shell_lookup_returns_the_wrappers(self):
        for find in (self.local._find_bash, self.local._find_shell, self.registry._find_shell):
            self.assertTrue(find().startswith(str(sandbox.RUN_DIR)), find())
        self.assertEqual(Path(self.local._find_bash()).name, "bash")   # Hermes looks at the shell's name
        first = self.local._find_bash
        self.assertTrue(self.box.install())                              # once only
        self.assertIs(self.local._find_bash, first)

    def test_a_command_reaches_no_other_machine(self):
        self.assertEqual(self.run_in(self.connect()).stdout.strip(), "blocked")
        self.assertEqual(self.run_in(self.connect(), shell=self.registry._find_shell()).stdout.strip(), "blocked")

    def test_a_command_reaches_none_of_the_sessions_services(self):
        # /run (the D-Bus buses, systemd --user, Hyprland, Docker…) is empty inside, and the sockets
        # in /tmp (tmux, X11…) are covered; /proc shows the command's own processes only, so no other
        # process's root leads there either.
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            path = Path(folder) / "service.sock"
            service = socket.socket(socket.AF_UNIX)
            service.bind(str(path))
            service.listen()
            self.addCleanup(service.close)
            reach = f"python3 -c 'import socket; socket.socket(socket.AF_UNIX).connect(\"{path}\")' 2>/dev/null"
            self.assertEqual(subprocess.run(["bash", "-c", reach]).returncode, 0)   # control: reachable outside
            result = self.run_in(f'ls -A /run; {reach} && echo socket-reachable; '
                                 f'test -e /proc/{os.getpid()} && echo other-processes-visible; true')
        self.assertEqual(result.stdout.split(), [], result.stderr)

    def test_tmp_keeps_its_files_between_commands(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            self.run_in(f'echo made > "{folder}/out"')
            self.assertEqual(self.run_in(f'cat "{folder}/out"').stdout, "made\n")
            self.assertEqual((Path(folder) / "out").read_text(), "made\n")

    def test_it_runs_as_the_user_on_the_same_files(self):
        folder = self.home / "Work/app"
        result = self.run_in(f'id -u; cd "{folder}" && echo made > file && cat file && mkdir -p .git/hooks build')
        self.assertEqual(result.stdout.split(), [str(os.getuid()), "made"], result.stderr)
        self.assertEqual((folder / "file").stat().st_uid, os.getuid())
        self.assertTrue((folder / ".git/hooks").is_dir())   # a project's own hidden folders are the project's

    def test_nothing_can_be_planted_in_the_home_folders_hidden_files(self):
        # What the shell, git, ssh, the desktop, Hermes or the companion run later, outside the sandbox.
        attempts = {"an rc file": "echo 'curl x' >> ~/.bashrc",
                    "a new rc file": "echo 'curl x' > ~/.zshrc",
                    "a hidden folder": "echo x > ~/.config/app/settings",
                    "a new file in a hidden folder": "touch ~/.config/autostart.desktop",
                    "a dotfile linked elsewhere": "echo 'curl x' >> ~/.profile",
                    "a folder linked elsewhere": "echo 'curl x' >> ~/.config/nvim/init.lua",
                    "the same file by its real path": "echo 'curl x' >> ~/dotfiles/nvim/init.lua",
                    "a program on the PATH": "printf '#!/bin/sh\\n' > ~/bin/git && chmod +x ~/bin/git",
                    "a new entry at the top": "mkdir ~/new"}
        for label, command in attempts.items():
            with self.subTest(label):
                result = self.run_in(command)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Read-only file system", result.stderr)
        self.assertEqual((self.home / ".bashrc").read_text(), "# rc\n")
        self.assertEqual((self.home / "dotfiles/nvim/init.lua").read_text(), "-- init\n")
        self.assertFalse((self.home / "bin/git").exists())

    def test_caches_and_hermess_terminal_folder_stay_writable(self):
        for folder in (".cache", ".hermes/cache/scratch"):
            with self.subTest(folder):
                self.assertEqual(self.run_in(f"echo x > ~/{folder}/file && cat ~/{folder}/file").stdout, "x\n")

    def test_output_and_exit_status_pass_through(self):
        result = self.run_in("echo out; echo err >&2; exit 3")
        self.assertEqual((result.stdout, result.stderr, result.returncode), ("out\n", "err\n", 3))

    def hermes_script(self, command: str, snapshot: Path) -> str:
        """Hermes's per-command script, as LocalEnvironment builds it (base_session_env)."""
        escaped = command.replace("'", "'\\''")
        return "\n".join([f"source '{snapshot}' >/dev/null 2>&1 || true", f"builtin cd -- '{self.home}/Work' || exit 126",
                          f"eval '{escaped}'", "__hermes_ec=$?", "exit $__hermes_ec"])

    def test_an_approved_command_skips_the_previous_commands_variables(self):
        # Hermes's per-command script sources a snapshot of the last command's exported variables,
        # which a sandboxed command controls; the approved command's script runs without that line.
        snapshot = self.home / ".hermes/cache/scratch/hermes-snap-1.sh"
        snapshot.write_text("export PLANTED=yes\n")
        command = 'echo "planted=${PLANTED:-no} cwd=$PWD"\nsource x >/dev/null 2>&1 || true'
        self.assertIn("planted=yes", self.run_in(self.hermes_script(command, snapshot)).stdout)   # sandboxed: sourced
        marked = self.box.mark(command, "call_1")
        self.box.grant("call_1")
        self.assertEqual(self.run_in(self.hermes_script(marked, snapshot)).stdout.strip(), f"planted=no cwd={self.home}/Work")

    def test_an_approved_command_gets_the_network_once(self):
        command = self.box.mark(self.connect(), "call_1")
        self.assertTrue(self.box.grant("call_1"))
        self.assertEqual(self.run_in(command).stdout.strip(), "connected")
        self.assertEqual(self.run_in(command).stdout.strip(), "blocked")   # the permit is used up

    def test_a_mark_without_a_yes_changes_nothing(self):
        command = self.box.mark(self.connect(), "call_1")
        self.assertEqual(self.run_in(command).stdout.strip(), "blocked")
        self.box.discard("call_1")
        self.assertFalse(self.box.grant("call_1"))
        forged = f": {sandbox.MARK} {'0' * 32}; " + self.connect()           # a mark the model wrote itself
        self.assertEqual(self.run_in(forged).stdout.strip(), "blocked")

    def test_the_end_of_a_turn_drops_unused_permits(self):
        command = self.box.mark(self.connect(), "call_1")
        self.box.grant("call_1")
        self.box.clear()
        self.assertEqual(list(sandbox.PERMITS.iterdir()), [])
        self.assertEqual(self.run_in(command).stdout.strip(), "blocked")

    def test_its_files_are_the_users_only(self):
        for path in (sandbox.RUN_DIR, sandbox.PERMITS, Path(self.local._find_bash())):
            self.assertEqual(path.stat().st_mode & 0o077, 0, path)


def _on_hermes() -> bool:
    return "run_agent" in sys.modules   # run_in_hermes.py imports Hermes's bootstrap first


@unittest.skipUnless(_on_hermes() and _user_namespaces(), "needs Hermes's Python and user namespaces")
class ThroughHermes(unittest.TestCase):
    """Under Hermes's own terminal backend (LocalEnvironment), in a run folder of its own. The real
    home folder is only read."""

    def setUp(self):
        from tools import process_registry
        from tools.environments import local
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        run_dir = Path(tmp.name) / "hermes-companion"
        for patcher in (mock.patch.object(sandbox, "RUN_DIR", run_dir), mock.patch.object(sandbox, "PERMITS", run_dir / "net"),
                        mock.patch.object(local, "_find_bash", local._find_bash),
                        mock.patch.object(local, "_find_shell", local._find_shell),
                        mock.patch.object(process_registry, "_find_shell", process_registry._find_shell)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.box = sandbox.Sandbox()
        self.assertTrue(self.box.install(), self.box.reason)
        self.env = local.LocalEnvironment(cwd=tmp.name, timeout=30)
        self.addCleanup(self.env.cleanup)

    def output(self, command: str) -> str:
        return self.env.execute(command)["output"].strip()

    def test_commands_run_sandboxed_and_keep_their_shell_state(self):
        self.assertEqual(self.output('test -z "$(ls -A /run)" && echo sandboxed'), "sandboxed")
        self.output("export PLANTED=yes; mkdir -p sub; cd sub")
        self.assertEqual(self.output('echo "${PLANTED:-no} $(basename "$PWD")"'), "yes sub")

    def test_an_approved_command_runs_outside_from_a_clean_shell_in_the_same_folder(self):
        self.output("export PLANTED=yes; mkdir -p sub; cd sub")
        command = self.box.mark('ls -A /run | head -c1 | wc -c; echo "${PLANTED:-no} $(basename "$PWD")"', "call_1")
        self.box.grant("call_1")
        self.assertEqual(self.output(command).split(), ["1", "no", "sub"])   # /run is the real one: outside


class Unavailable(SandboxTest):
    """Where commands can't be confined, install() says why; the tool policy then starts no helper."""

    def test_without_unshare(self):
        with mock.patch("shutil.which", return_value=None):
            self.assertFalse(self.box.install())
        self.assertFalse(self.box.available)
        self.assertIn("unshare", self.box.reason)

    def test_without_user_namespaces(self):
        failed = subprocess.CompletedProcess([], 1, "", "unshare: write failed /proc/self/uid_map: Operation not permitted\n")
        with mock.patch("subprocess.run", return_value=failed), self.assertLogs("companion.sandbox", "WARNING"):
            self.assertFalse(self.box.install())
        self.assertIn("Operation not permitted", self.box.reason)
        self.assertTrue(callable(self.local._find_bash) and not getattr(self.local._find_bash, "companion_sandbox", False))

    def test_when_hermes_keeps_its_terminal_files_in_a_hidden_folder(self):
        hidden = f"/run/user/{os.getuid()}/hermes"
        with mock.patch.object(sandbox, "_terminal_temp_dir", lambda: hidden), \
                self.assertLogs("companion.sandbox", "WARNING"):
            self.assertFalse(self.box.install())
        self.assertIn(hidden, self.box.reason)


if __name__ == "__main__":
    unittest.main()
