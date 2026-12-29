"""Helper commands run without network access, and without reach to the session's services.

Hermes runs a helper's terminal commands (foreground and background) through a shell it locates with
``tools.environments.local._find_bash`` / ``_find_shell``. In this process both return a small
wrapper that starts that shell in new namespaces (util-linux ``unshare``, no root needed):

- network: none but a loopback that stays down, so no program or script can reach another machine;
- mounts: a private, empty ``/run``, and in ``/tmp`` every socket covered by ``/dev/null``. Those
  are where the services that could run something outside these namespaces for the command listen
  (the D-Bus buses, ``systemd-run --user``, Hyprland, Docker in ``/run``; tmux, X11, editors' servers
  in ``/tmp``). ``/tmp``'s files stay, so a helper's commands can hand each other files there.
  The home folder's top level is read-only, with its ordinary files and folders writable again:
  its hidden files and folders (except ``~/.cache`` and Hermes's terminal folder) can't be changed or
  added, nor the folders on the PATH inside it. So a command can't plant something the shell, git,
  ssh, the desktop, Hermes or the companion would run later, outside the sandbox;
- processes: a ``/proc`` showing only the command's own, so no path through another process reaches
  those sockets either.

It runs as the same user, on the same files. Two user namespaces are nested for that: the outer one
maps the user to root so it can mount, the inner one maps them back.

A command the tool policy recognizes as needing the network is put to the user first (with network
access named on its card). Only when they say yes does it run outside the namespaces: the policy marks
that one call (``: hermes-companion-network <token>;`` in front of the command, see ``mark``), the
approval writes a one-time permit file named by the token (``grant``), and the wrapper removes the
permit as it starts the shell. The model never sees the token, and a permit works once. That command
starts from a clean shell: Hermes carries each command's exported variables to the next through a
snapshot file, which a command in the sandbox can set (PATH, LD_PRELOAD, GIT_SSH_COMMAND…), so the
approved one runs Hermes's script without sourcing it (``_APPROVED``).
"""
from __future__ import annotations

import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

log = logging.getLogger("companion.sandbox")

RUN_DIR = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "hermes-companion"
PERMITS = RUN_DIR / "net"
MARK = "hermes-companion-network"
OUTER_ARGS = ["--user", "--map-root-user", "--net", "--mount", "--pid", "--fork", "--kill-child", "--mount-proc"]
HIDDEN = ("/run",)    # replaced by empty folders inside the namespaces
SOCKET_DIRS = ("/tmp",)   # their sockets are covered by /dev/null inside the namespaces

_WRAPPER = """#!/bin/bash
# Hermes Companion: start {real} for a helper command without network access, unless the command
# carries a one-time permit written after the user said yes (daemon/sandbox.py). Generated; do not edit.
for arg in "$@"; do
  if [[ $arg =~ :\\ {mark}\\ ([0-9a-f]{{32}})\\; ]] && rm -- "{permits}/${{BASH_REMATCH[1]}}" 2>/dev/null; then
    exec "{python}" -I -S "{approved}" "{real}" "$@"
  fi
done
exec "{unshare}" {outer} -- "{python}" -I -S "{inner}" "{real}" "$@"
"""

# Run by the system Python for a command the user approved, outside the namespaces: Hermes's script for
# it, minus the line that sources the previous commands' exported variables.
_APPROVED = """# Hermes Companion: run an approved command without the state earlier commands left (daemon/sandbox.py).
# Generated; do not edit.
import os, re, sys

SOURCE = re.compile(r"^source .+ >/dev/null 2>&1 \\|\\| true$")


def clean(arg):
    lines = arg.split("\\n")
    for i, line in enumerate(lines):
        if line.startswith(("builtin cd -- ", "eval '")):
            break   # past Hermes's preamble: the rest is the command itself
        if SOURCE.match(line):
            return "\\n".join(lines[:i] + lines[i + 1:])
    return arg


real = sys.argv[1]
os.execv(real, [real] + [clean(arg) for arg in sys.argv[2:]])
"""

# Run by the system Python (isolated, no site packages), as root of the new namespaces. One process
# makes every mount: a socket in /tmp each costs one system call, not one `mount` process.
_INNER = """# Hermes Companion: inside the new namespaces as their root, hide the session's sockets, then become
# the user again (daemon/sandbox.py). Generated; do not edit.
import ctypes, os, stat, sys

HIDDEN, SOCKET_DIRS, UNSHARE, UID, GID = {hidden!r}, {socket_dirs!r}, {unshare!r}, {uid}, {gid}
HOME, READ_ONLY, WRITABLE = {home!r}, {read_only!r}, {writable!r}
MS_RDONLY, MS_NOSUID, MS_NODEV, MS_NOEXEC, MS_REMOUNT = 1, 2, 4, 8, 32
MS_NOATIME, MS_NODIRATIME, MS_BIND, MS_REC, MS_RELATIME, MS_STRICTATIME = 1024, 2048, 4096, 16384, 1 << 21, 1 << 24
ST_NOATIME, ST_RELATIME = 1024, 4096
libc = ctypes.CDLL(None, use_errno=True)


def mount(source, target, fstype, flags, data):
    if libc.mount(source and source.encode(), target.encode(), fstype and fstype.encode(), flags, data and data.encode()):
        sys.stderr.write("Hermes Companion: could not set up the sandbox for this command (%s: %s)\\n"
                         % (target, os.strerror(ctypes.get_errno())))
        sys.exit(70)


def sockets(top, depth=4):
    try:
        device = os.lstat(top).st_dev
        entries = list(os.scandir(top))
    except OSError:
        return
    for entry in entries:
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISSOCK(st.st_mode):
            yield entry.path
        elif stat.S_ISDIR(st.st_mode) and depth > 1 and st.st_dev == device:
            yield from sockets(entry.path, depth - 1)


def rebind(path, read_only):
    # A remount must keep the flags the mount was made with outside (the kernel locks them).
    have = os.statvfs(path).f_flag
    flags = have & (MS_NOSUID | MS_NODEV | MS_NOEXEC | MS_NOATIME | MS_NODIRATIME)
    flags |= MS_RELATIME if have & ST_RELATIME else 0 if have & ST_NOATIME else MS_STRICTATIME
    mount(path, path, None, MS_BIND | MS_REC, None)
    mount(None, path, None, MS_REMOUNT | MS_BIND | flags | (MS_RDONLY if read_only else 0), None)


def entries(folder):
    try:
        return [(e.name, e.path, e.stat(follow_symlinks=False).st_mode) for e in os.scandir(folder)]
    except OSError:
        return []


# The home folder's top level read-only: no hidden file or folder there can be changed or added.
rebind(HOME, read_only=True)
# Its ordinary files and folders writable again. Not symlinks: binding one would bind where it
# leads, which may be a hidden folder.
for name, path, mode in entries(HOME):
    if not name.startswith(".") and (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
        rebind(path, read_only=False)
# Hidden folders mounted on their own (a bind of HOME leaves them writable), and what the links among
# the hidden entries (top level, and up to `depth` levels into hidden folders) lead to in the writable
# part of HOME: a dotfiles folder ~/.bashrc or ~/.config/nvim links into.
def hidden_links(depth=2):
    device = os.lstat(HOME).st_dev
    todo = [(path, depth) for name, path, mode in entries(HOME) if name.startswith(".") and path not in WRITABLE]
    while todo:
        path, left = todo.pop()
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode):
            target = os.path.realpath(path)
            rel = os.path.relpath(target, HOME)
            if not rel.startswith(".") and plain(target):   # inside HOME, in its writable part
                yield target
        elif stat.S_ISDIR(st.st_mode):
            if left == depth and st.st_dev != device:
                yield path                                     # a hidden folder mounted on its own
            if left > 1:
                todo += [(p, left - 1) for _, p, _ in entries(path)]


def plain(path):
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return False
    return stat.S_ISDIR(mode) or stat.S_ISREG(mode)


for path in sorted(set(hidden_links())) + list(READ_ONLY):   # and folders on the PATH inside HOME
    if plain(path):
        rebind(path, read_only=True)
for path in WRITABLE:        # ~/.cache, Hermes's terminal folder
    if os.path.isdir(path):
        rebind(path, read_only=False)
for folder in HIDDEN:
    mount("hermes-companion", folder, "tmpfs", MS_NOSUID | MS_NODEV, "mode=1777")
for top in SOCKET_DIRS:
    for path in list(sockets(top)):
        mount("/dev/null", path, None, MS_BIND, None)
os.execv(UNSHARE, [UNSHARE, "--user", "--map-user=%d" % UID, "--map-group=%d" % GID, "--"] + sys.argv[1:])
"""


def _path_dirs_in(home: str, bash: str) -> tuple:
    """The folders on the PATH (the daemon's, and a login shell's) inside the home folder that aren't
    hidden ones (those are read-only in the sandbox anyway): a command must not plant a program there
    that an approved command, or the user, would then run."""
    dirs = os.environ.get("PATH", "").split(":")
    try:
        login = subprocess.run([bash, "-lc", 'printf %s "$PATH"'], capture_output=True, text=True, timeout=10)
        dirs += login.stdout.split(":")
    except (OSError, subprocess.SubprocessError):
        pass
    out = []
    for d in dirs:
        real = os.path.realpath(d) if d.startswith("/") else ""
        rel = os.path.relpath(real, home) if real.startswith(home + "/") else ""
        if rel and not rel.startswith(".") and os.path.isdir(real) and real not in out:
            out.append(real)
    return tuple(out)


def _terminal_temp_dir() -> str:
    """Where Hermes's local terminal keeps its state files (LocalEnvironment's temp dir, same order)."""
    for var in ("TERMINAL_TEMP_DIR", "TMPDIR", "TMP", "TEMP"):
        value = os.environ.get(var, "")
        if value.startswith("/"):
            return value
    return tempfile.gettempdir()


class Sandbox:
    def __init__(self):
        self.available = False
        self.reason = "not set up"
        self._pending: dict[str, tuple[str, float]] = {}   # tool call id -> (token, when marked)
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- setup
    def install(self) -> bool:
        """Write the wrappers, check that a command runs in them, and point Hermes's shell lookup
        at them. False (with `reason`) when helper commands can't be confined; the tool policy then
        refuses helpers."""
        try:
            unshare = shutil.which("unshare") or ""
            if not unshare:
                raise RuntimeError("unshare (util-linux) not found")
            temp = os.path.realpath(_terminal_temp_dir())
            if any(temp == d or temp.startswith(d + "/") for d in HIDDEN):
                raise RuntimeError(f"Hermes's terminal keeps its files in {temp}, which the sandbox hides")
            from tools import process_registry
            from tools.environments import local
            find_bash, find_shell = local._find_bash, local._find_shell
            if getattr(find_bash, "companion_sandbox", False):
                self.available, self.reason = True, ""
                return True
            for d in (RUN_DIR, PERMITS):
                d.mkdir(mode=0o700, parents=True, exist_ok=True)
                os.chmod(d, 0o700)
            self.clear()
            python = shutil.which("python3", path="/usr/bin:/bin") or sys.executable
            home = os.path.realpath(os.path.expanduser("~"))
            writable = tuple(sorted({os.path.join(home, ".cache"), temp}))
            inner = RUN_DIR / "sandbox-inner.py"
            inner.write_text(_INNER.format(hidden=HIDDEN, socket_dirs=SOCKET_DIRS, unshare=unshare, uid=os.getuid(),
                                           gid=os.getgid(), home=home, read_only=_path_dirs_in(home, find_bash()),
                                           writable=writable))
            approved = RUN_DIR / "sandbox-approved.py"
            approved.write_text(_APPROVED)
            for f in (inner, approved):
                os.chmod(f, 0o600)
            bash = self._wrapper("bash", find_bash(), unshare, python, inner, approved)
            shell = self._wrapper("shell", find_shell(), unshare, python, inner, approved)
            probe = subprocess.run(
                [bash, "-c", f'test "$(id -u)" = {os.getuid()} && test -z "$(ls -A /run)" && ! test -w "{home}"'
                             f' && test -w "{temp}"'],
                capture_output=True, text=True, timeout=15)
            if probe.returncode != 0:
                raise RuntimeError("unprivileged user namespaces are unavailable: "
                                   + (probe.stderr.strip().splitlines() or [f"exit {probe.returncode}"])[-1])

            def _find_bash() -> str:
                return bash

            def _find_shell() -> str:
                return shell
            _find_bash.companion_sandbox = _find_shell.companion_sandbox = True
            local._find_bash, local._find_shell = _find_bash, _find_shell
            if hasattr(process_registry, "_find_shell"):
                process_registry._find_shell = _find_shell
        except Exception as e:  # noqa: BLE001
            self.available, self.reason = False, str(e) or type(e).__name__
            log.warning("helper commands can't be confined, so helpers are refused: %s", self.reason)
            return False
        self.available, self.reason = True, ""
        log.info("helper commands run without network access (%s)", unshare)
        return True

    @staticmethod
    def _wrapper(name: str, real: str, unshare: str, python: str, inner: Path, approved: Path) -> str:
        # Hermes looks at the shell's name (bash or not), so the wrapper keeps it.
        path = RUN_DIR / Path(real).name if name == "bash" else RUN_DIR / "login" / Path(real).name
        path.parent.mkdir(mode=0o700, exist_ok=True)
        path.write_text(_WRAPPER.format(real=real, mark=MARK, permits=PERMITS, unshare=unshare,
                                        outer=" ".join(OUTER_ARGS), python=python, inner=inner, approved=approved))
        os.chmod(path, 0o700)
        return str(path)

    # ---------------------------------------------------------------- permits
    def mark(self, command: str, call_id: str) -> str:
        """`command` marked for a network permit, granted only if the user then says yes."""
        token = secrets.token_hex(16)
        with self._lock:
            self._pending[call_id] = token
        return f": {MARK} {token}; {command}"

    def grant(self, call_id: str) -> bool:
        """The user said yes: write the permit for that call's marked command."""
        with self._lock:
            token = self._pending.pop(call_id, None)
        if not token:
            return False
        fd = os.open(PERMITS / token, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        return True

    @staticmethod
    def permitted(token: str) -> bool:
        """A permit for `token` is waiting (the user said yes; the command has not started)."""
        return bool(re.fullmatch(r"[0-9a-f]{32}", token or "")) and (PERMITS / token).is_file()

    def discard(self, call_id: str):
        with self._lock:
            self._pending.pop(call_id, None)

    def clear(self):
        """Drop every mark and unused permit. Called at the end of each turn: the turn's commands
        have started by then (a helper runs inside its turn), so a permit left over is never used."""
        with self._lock:
            self._pending.clear()
        for p in PERMITS.glob("*") if PERMITS.is_dir() else []:
            try:
                p.unlink()
            except OSError:
                pass


SANDBOX = Sandbox()
