"""Tool policy and action layer.

Tool policy, enforced in Hermes's ``pre_tool_call`` hook before a tool runs, Actions on or off:
  screen ticks  no tools: every call made during a screen tick is refused. A tick is driven by what
                is on screen, which whoever wrote a webpage, a message or a window title controls
                too, so it must not be able to read files or reach the network.
  requests      only a fixed set of tools runs (ALLOWED_TOOLS); anything else is refused, image
                tools included, since Hermes may hand an image to an auxiliary model of another
                provider. Once the conversation holds local data (a file read or search, a helper's
                command output), a web search or page fetch asks the user first and shows the query
                or URLs. A page fetch to an address neither the request nor a web result named asks
                too. Reading or searching the home folder's hidden files and folders asks. A web
                search answered by a language model (Hermes's xai / openai-native backends) is refused.
  helper tasks  with Actions on, each ``delegate_task`` asks the user first and shows all of the task
                (at most TASK_MAX characters); a task carrying images or Hermes's hidden
                mixture-of-agents marker is refused. A helper runs on the companion's model with no
                fallback provider (brain.contain_helpers), and only on the local terminal backend.
The hook itself only escalates; Hermes's approval gate then asks the user through the Approver.
Hermes's approvals run in manual mode in this process (manual_approvals); where its gate would
still let a call through without asking (yolo), the call is refused instead. What is spoken names
no detail (spoken text goes to Hermes's text-to-speech service); the details are on the card.

Action policy for the helper's commands (fixed, no modes):
  network   every command runs without network access and without the session's services
            (sandbox.py); one that needs the network (needs_network) asks first, naming it, and
            runs outside the sandbox only on a yes
  tier 0-3  auto   — anything Hermes' guards don't flag, writes/deletes inside allowed roots
  tier 4    ask    — Hermes dangerous-pattern / Tirith findings, paths outside allowed roots,
                     hidden files and folders of the home folder
  tier 5    refuse — Hermes hardline floors (never bypassable), sudo/pkexec, system-scope systemctl

The companion itself never runs commands: it calls ``delegate_task`` and the child gets
``terminal`` + ``file`` tools. Every child command passes through Hermes' own approval gate
(``check_all_command_guards``), which calls back into :class:`Approver` — toast with
Run/Skip + voice yes/no, 30 s timeout = deny.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shlex
import tempfile
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, NamedTuple, Optional

from sandbox import MARK, SANDBOX
from state import private_dir

log = logging.getLogger("companion.actions")


class HermesChanged(RuntimeError):
    """This Hermes lacks something the companion relies on to keep its data on the picked models
    (a setting it switches off, a function it replaces). The companion refuses to run rather than
    run without that protection."""

    def __init__(self, what: str):
        super().__init__(f"This Hermes version changed {what}, which Hermes Companion relies on to keep your "
                         "data on the models you picked. Update the companion, or stay on a Hermes it supports.")

STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "hermes-companion"
AUDIT_FILE = STATE_DIR / "actions.jsonl"
DECISION_FILE = STATE_DIR / "decision.json"   # written by the shell toast buttons

HOME = Path.home().resolve()
APPROVAL_TIMEOUT = 30.0

# Tier 5 additions on top of Hermes' hardline floors.
_REFUSE_RE = re.compile(
    r"(^|[\s;&|(])(sudo|doas|pkexec|su)\b"
    r"|(^|[\s;&|(])systemctl\s+(?!--user\b)(start|stop|restart|enable|disable|mask|poweroff|reboot|halt|kexec)\b"
    r"|(^|[\s;&|(])(shutdown|reboot|poweroff|halt|init\s+[06]|telinit)\b"
    r"|(^|[\s;&|(])(mkfs|fdisk|parted|wipefs|dd)\b"
    r"|/etc/(sudoers|passwd|shadow)\b",
    re.I,
)


# ------------------------------------------------------------------ classification
def _paths_in(command: str) -> list[Path]:
    """Absolute or ~ paths mentioned in a command (best effort; used for the roots check)."""
    out = []
    try:
        toks = shlex.split(command, posix=True)
    except ValueError:
        toks = command.split()
    for t in toks:
        t = t.split("=", 1)[1] if t.startswith("--") and "=" in t else t
        t = re.sub(r"^\$(HOME\b|\{HOME\})", "~", t)
        if t.startswith(("/", "~")):
            try:
                out.append(Path(os.path.expanduser(t)).resolve())
            except Exception:
                pass
    return out


def outside_allowed_roots(command: str) -> Optional[str]:
    """First path that is outside $HOME or is a dotfile/dot-dir under $HOME, else None."""
    scratch = _scratch()
    for p in _paths_in(command):
        if p == Path("/tmp") or str(p).startswith(("/tmp/", "/dev/null")):
            continue
        if scratch is not None and scratch != HOME and (p == scratch or scratch in p.parents):
            continue   # the temporary folder, wherever TMPDIR puts it
        try:
            rel = p.relative_to(HOME)
        except ValueError:
            return str(p)
        if any(part.startswith(".") for part in rel.parts):
            return str(p)
    return None


def _scratch() -> Optional[Path]:
    """The temporary folder (Hermes points TMPDIR at ~/.hermes/cache/scratch): its files are the
    helper's own, not settings."""
    try:
        return Path(tempfile.gettempdir()).resolve()
    except (OSError, RuntimeError):
        return None


def home_dotpath(path: str) -> Optional[str]:
    """`path` (absolute or ~) if it lies in a hidden file or folder of the home folder, where
    settings and credentials live (~/.config, ~/.ssh, ~/.netrc, ~/.hermes…), else None. The
    temporary folder is not counted."""
    try:
        p = Path(os.path.expanduser(path)).resolve()
        rel = p.relative_to(HOME)
    except (ValueError, OSError, RuntimeError):
        return None
    scratch = _scratch()
    if scratch is not None and scratch != HOME and (p == scratch or scratch in p.parents):
        return None
    return str(p) if any(part.startswith(".") for part in rel.parts) else None


# Programs whose job is the network, and package/source tools when they fetch or publish. Only for
# the card: a command not matched here still runs without network access (see sandbox.py).
_NET_WORD = r"(?:^|[\s;&|(`]|\$\()"
_NETWORK_RE = re.compile(
    _NET_WORD + r"(curl|wget2?|aria2c|nc|ncat|netcat|socat|telnet|ssh|scp|sftp|rsync|ftp|lftp|ping6?|dig|nslookup|"
    r"traceroute|tracepath|mtr|nmap|whois|xh|websocat|yt-dlp|youtube-dl|gh|glab|xdg-open|hermes|"
    r"npx|uvx|bunx|pipx)\b"
    r"|" + _NET_WORD + r"(git|pip3?|uv|npm|pnpm|yarn|bun|deno|cargo|gem|composer|go|pacman|yay|paru|flatpak|docker|"
    r"podman|ollama|huggingface-cli|hf|omarchy)\b[^;&|\n]*?\s(clone|fetch|pull|push|ls-remote|submodule|install|add|"
    r"update|upgrade|sync|download|get|publish|login|run|-S\w*)\b"
    r"|\bhttp\.server\b|\b(urllib|requests|httpx|aiohttp|websockets?|socket|smtplib|ftplib|paramiko)\b|/dev/(tcp|udp)/",
    re.I,
)


def needs_network(command: str) -> bool:
    return bool(_NETWORK_RE.search(command))


def classify(command: str) -> tuple[int, str]:
    """Return (tier, reason). Uses Hermes' detectors; 5 = refuse, 4 = ask, else 0."""
    from tools.approval_detection import detect_dangerous_command, detect_hardline_command

    hard, desc = detect_hardline_command(command)
    if hard:
        return 5, f"hardline: {desc}"
    if _REFUSE_RE.search(command):
        return 5, "privileged / system-level command"
    bad_path = outside_allowed_roots(command)
    mutating = re.search(r"(^|[\s;&|(])(rm|mv|cp|tee|truncate|shred|chmod|chown|ln|sed\s+-i|>+)\b", command)
    if bad_path and mutating:
        return 4, f"touches a path outside allowed roots: {bad_path}"
    dot = next((str(p) for p in _paths_in(command) if home_dotpath(str(p))), None)
    if dot:
        return 4, f"reads or changes a hidden file or folder in your home: {dot}"
    danger, key, desc = detect_dangerous_command(command)
    if danger:
        return 4, desc or key or "dangerous pattern"
    if re.search(r"(^|[\s;&|(])(pkill|killall|kill\s+-9)\b", command):
        return 4, "kills processes by name"
    if re.search(r"(\.ssh/|\.gnupg/|\.aws/|\.env\b|auth\.json|credentials|id_(rsa|ed25519)|\.pem\b|token)", command, re.I):
        return 4, "reads or touches credentials"
    return 0, "ok"


# ------------------------------------------------------------------ audit
def audit(entry: dict):
    private_dir(STATE_DIR)
    entry = {"ts": time.time(), **entry}
    with AUDIT_FILE.open("a") as f:
        f.write(json.dumps(entry) + "\n")


# ------------------------------------------------------------------ approval
class Approver:
    """Human-in-the-loop: Hermes's approval gates call it, from the tool's thread. Toast buttons write
    DECISION_FILE; voice listens for yes/no. First answer wins; silence = deny.

    Each request gets an id, published as `approval` while it waits and carried by its toast. A
    button answer names that id (see decide()), so a card left over from an earlier, settled
    request can never answer a newer one."""

    def __init__(self, toast: Callable[..., None], speak: Callable[[str], None],
                 listen_yes_no: Callable[[float, threading.Event], Optional[bool]],
                 set_status: Callable[[str], None],
                 publish: Callable[[Optional[dict]], None] = lambda pending: None):
        self.toast, self.speak, self.listen_yes_no, self.set_status = toast, speak, listen_yes_no, set_status
        self.publish = publish
        self._lock = threading.Lock()

    def __call__(self, command: str, description: str, *, allow_permanent: bool = True,
                 allow_session: bool = True, smart_denied: bool = False, **_) -> str:
        """Returns "once" or "deny", never a standing approval. Plugin escalations arrive with a
        placeholder command (`<tool> (plugin approval rule)`) and the hook's message: the
        companion's own carry a card (see _escalate); Hermes's dangerous-command gate passes the
        real command."""
        if _PLUGIN_TARGET_RE.fullmatch(command or ""):
            card = _take_card(description or "") or _Card(
                description or command, "plugin approval", "May I allow what's on the card?",
                {"kind": "approval", "plugin": description or command})
            with self._lock:
                decision = self._ask(card.text, card.note, card.question)
                if card.entry.get("kind") == "network":
                    if decision and not SANDBOX.grant(card.entry.get("call", "")):
                        log.warning("network permit for %r was not pending; it runs without network", card.text)
                    elif not decision:
                        SANDBOX.discard(card.entry.get("call", ""))
                audit({**card.entry, "decision": decision})
            return "once" if decision else "deny"
        command, token = unmark(command)
        with self._lock:
            tier, reason = classify(command)
            if tier >= 5:
                audit({"kind": "refused", "command": command, "reason": reason})
                self.toast(f"Refused: {command}", "held", reason)
                return "deny"
            if token and SANDBOX.permitted(token):
                # The user just said yes to this very command on its network card, which named
                # this reason too (classify uses the same detectors as Hermes's gate).
                audit({"kind": "approval", "command": command, "reason": description or reason, "decision": True,
                       "note": "approved on its network card"})
                return "once"
            decision = self._ask(command, description or reason, "May I run the command on the card?")
            audit({"kind": "approval", "command": command, "reason": description or reason, "decision": decision})
            return "once" if decision else "deny"

    def _ask(self, text: str, note: str, question: str) -> bool:
        """One approval request; the caller holds self._lock. True only for an explicit yes."""
        request = secrets.token_hex(8)
        DECISION_FILE.unlink(missing_ok=True)
        self.set_status("approval")
        self.publish({"id": request, "command": text, "expires": time.time() + APPROVAL_TIMEOUT})
        try:
            self.toast(text, "approval", note, request=request)
            self.speak(f"{question} Say yes or no.")
            decision = self._wait(request, APPROVAL_TIMEOUT)
        finally:
            self.publish(None)   # settled: its card and any late answer to it no longer count
        self.set_status("thinking")
        return decision

    def _wait(self, request: str, timeout: float) -> bool:
        result: dict = {}
        done = threading.Event()   # set once settled; also stops this request's voice listener

        def voice():
            # Listen again after an utterance that is no answer ("hmm, what is that?"), until
            # the request is settled or times out.
            end = time.monotonic() + timeout
            while not done.is_set() and end - time.monotonic() > 0.5:
                started = time.monotonic()
                v = self.listen_yes_no(end - time.monotonic(), done)
                if v is not None:
                    if not done.is_set():
                        result.setdefault("v", v)
                        done.set()
                    return
                if time.monotonic() - started < 0.5:
                    return   # no microphone (or it is busy): the card's buttons still answer

        threading.Thread(target=voice, daemon=True).start()
        deadline = time.time() + timeout
        while time.time() < deadline and not done.is_set():
            try:
                d = json.loads(DECISION_FILE.read_text())
            except (OSError, ValueError):
                d = None
            # Only an answer naming this request counts. decide() already refuses others; one
            # that slips past (a request settled between that check and the write) stays unread.
            if isinstance(d, dict) and d.get("request") == request:
                result.setdefault("v", d.get("approve") is True)
                done.set()
                break
            time.sleep(0.2)
        done.set()
        DECISION_FILE.unlink(missing_ok=True)
        return bool(result.get("v", False))


def decide(arg: str, pending: Optional[dict]) -> str:
    """`--ctl decide <request> <yes|no>`: answer the approval request with that id.

    `pending` is the request waiting now (the Approver's published `approval`). An answer for any
    other request is refused: its card outlived it, and nothing waits for that answer any more."""
    parts = arg.split()
    if len(parts) != 2:
        return "usage: decide <request> <yes|no>"
    request, answer = parts
    if not pending or request != pending.get("id"):
        return "stale: no such request is waiting"
    private_dir(DECISION_FILE.parent)
    tmp = DECISION_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"request": request, "approve": answer.lower() in ("yes", "run", "approve", "1", "true")}))
    os.replace(tmp, DECISION_FILE)
    return "decided"


def _spoken(command: str, limit: int = 120) -> str:
    c = command.strip().replace("\n", " ")
    return c if len(c) <= limit else c[:limit] + "… and more"


# A spoken answer counts only when it is one of these, said on its own: anything else heard while a
# card waits (a sentence with "okay" in it, someone else talking, a video) is not an answer.
YES_ANSWERS = {"yes", "yes please", "yes go ahead", "yes do it", "yes run it", "go ahead", "do it", "run it",
               "approve", "approved", "yes approve", "yes i approve", "i approve"}
NO_RE = re.compile(r"\b(no|nope|don'?t|do not|stop|cancel|skip|deny|abort)\b", re.I)


def parse_yes_no(text: str) -> Optional[bool]:
    """True for a standalone yes (YES_ANSWERS), False for anything with a no in it, None otherwise."""
    words = " ".join(re.sub(r"[^\w\s']", " ", (text or "").lower()).split())
    if not words:
        return None
    if NO_RE.search(words):
        return False
    return True if words in YES_ANSWERS else None


_UNMARK_RE = re.compile(r"^\s*:\s+" + re.escape(MARK) + r"\s+([0-9a-f]{32});\s?")


def unmark(command: str) -> tuple[str, Optional[str]]:
    """(command without the network-permit mark, its token or None); see sandbox.py."""
    m = _UNMARK_RE.match(command or "")
    return (command[m.end():], m.group(1)) if m else (command, None)


# ------------------------------------------------------------------ tool policy (pre-tool hook)
FILE_TOOLS = {"write_file", "patch", "read_file"}
SCREEN, REQUEST = "screen", "request"
# Tools that send their arguments off the machine.
OUTBOUND_TOOLS = {"web_search", "web_extract"}
# Tools whose results bring local data (file contents and names, command output) into the conversation.
LOCAL_DATA_TOOLS = {"read_file", "search_files", "terminal", "process_manage", "patch"}
# Everything a request, or a helper it starts, may run (brain gives the models the web and file
# toolsets, plus terminal and delegation with Actions on). Anything else is refused. That includes
# vision_analyze: Hermes may send an image, and the question about it, to an auxiliary vision model,
# which can belong to another provider than the one the user picked.
ALLOWED_TOOLS = OUTBOUND_TOOLS | LOCAL_DATA_TOOLS | {"write_file", "todo_list", "delegate_task"}
TASK_MAX = 1500   # characters of a helper task (goal + context): all of it is shown on its card
MOA_MARKER = "__HERMES_MOA_TURN"   # Hermes's hidden mixture-of-agents marker (hermes_cli.moa_config)
LLM_SEARCH_BACKENDS = {"xai", "openai-native"}   # web search answered by a language model
_URL_RE = re.compile(r"https?://[^\s\"'<>\\)\]}]+")


def _norm_url(url: str) -> str:
    return str(url).strip().split("#", 1)[0].rstrip("/.,;")


class ToolGuard:
    """What the tool policy knows about the conversation.

    `kind` is the turn running now: SCREEN, REQUEST, or None between turns. Turns never overlap
    (brain.TURN_LOCK) and Hermes runs the hook before each tool call of a turn, a helper's
    included, so one process-wide value is right on whichever thread a call runs.
    `local_data` stays set from the first local read until the conversation is forgotten: what a
    read brought in stays in the history, where a later turn could still send it out.
    `request` is the user's words for the request running now; `known_urls` the addresses web
    searches and fetched pages returned in this conversation. A page fetch to any other address asks
    first: screen content can steer the model, and an address is enough to carry data out."""

    def __init__(self):
        self.kind: Optional[str] = None
        self.local_data = False
        self.request = ""
        self.known_urls: set[str] = set()
        self.approver: Optional[Approver] = None
        self._lock = threading.Lock()
        self._forget_after_turn = False

    @contextmanager
    def turn(self, kind: str, request: str = ""):
        with self._lock:
            self.kind = kind
            self.request = request if kind == REQUEST else ""
        _bind_approver(self.approver)
        try:
            yield
        finally:
            with self._lock:
                self.kind, self.request = None, ""
                if self._forget_after_turn:
                    self.local_data = self._forget_after_turn = False
                    self.known_urls = set()
            SANDBOX.clear()

    def note_local_data(self):
        with self._lock:
            self.local_data = True

    def note_urls(self, text: str):
        found = {_norm_url(u) for u in _URL_RE.findall(text or "")}
        with self._lock:
            self.known_urls |= found

    def unrequested_urls(self, urls: list[str]) -> list[str]:
        """The URLs of a page fetch that neither the user's request nor an earlier web result named."""
        with self._lock:
            request, known = self.request, set(self.known_urls)
        return [u for u in urls if _norm_url(u) not in known and _norm_url(u) not in request]

    def forget(self):
        """The conversation was dropped. A turn still running keeps what it read until it ends
        (its reply is discarded then), so its later calls are still checked."""
        with self._lock:
            if self.kind is None:
                self.local_data = False
                self.known_urls = set()
            else:
                self._forget_after_turn = True


GUARD = ToolGuard()


def _bind_approver(approver: Optional[Approver]):
    """Hermes looks its approval callback up per thread (and hands it to a turn's tool workers), so
    a turn's thread needs it before Hermes's gate can ask the user about one of its calls."""
    if approver is None:
        return
    try:
        from tools.terminal_tool import set_approval_callback
        set_approval_callback(approver)
    except Exception:
        log.debug("approval callback not bound", exc_info=True)


# ------------------------------------------------------------------ asking (through Hermes's gate)
# A hook must answer at once: Hermes runs it on a worker capped at plugins.hook_callback_timeout
# (30 s by default), then refuses the call and skips the hook for a minute. So the hook only
# escalates ({"action": "approve"}); Hermes's approval gate then calls the Approver, from the tool's
# thread and without that cap. The card to show travels in the escalation's message as a token.
class _Card(NamedTuple):
    text: str        # card body: the command, query, URLs or task
    note: str        # card header
    question: str    # spoken
    entry: dict      # audit entry; the decision is added


_CARD_RE = re.compile(r"companion-ask ([0-9a-f]{12}): ")
_PLUGIN_TARGET_RE = re.compile(r"<[^<>]+> \(plugin approval rule\)")
_cards: "OrderedDict[str, _Card]" = OrderedDict()
_cards_lock = threading.Lock()
MAX_CARDS = 32   # cards Hermes's gate never collected (it did not ask) are dropped oldest first


def _take_card(description: str) -> Optional[_Card]:
    m = _CARD_RE.match(description)
    if not m:
        return None
    with _cards_lock:
        return _cards.pop(m.group(1), None)


def _hermes_gate_skips() -> bool:
    """True when Hermes's approval gate would approve without asking anyone: yolo, or
    `approvals.mode: off`. Also when this Hermes can't say, since then nobody may be asked."""
    try:
        from tools.approval import _yolo_active
        return bool(_yolo_active()) or _hermes_approval_mode() in ("off", "")
    except Exception:
        return True


def _escalate(text: str, note: str, question: str, entry: dict) -> dict:
    """Have Hermes's approval gate put this call to the user before it runs."""
    if _hermes_gate_skips():
        audit({**entry, "decision": False, "reason": "Hermes would not ask (approvals off or yolo)"})
        return _block("Refused by Hermes Companion: this needs the user's yes, and with Hermes's approvals turned off "
                      "(approvals.mode: off, or yolo) nobody would be asked. Tell them.")
    token = secrets.token_hex(6)
    with _cards_lock:
        _cards[token] = _Card(text, note, question, entry)
        while len(_cards) > MAX_CARDS:
            _cards.popitem(last=False)
    return {"action": "approve", "message": f"companion-ask {token}: {_spoken(text, 300)}", "rule_key": "companion"}


def _block(message: str) -> dict:
    return {"action": "block", "message": message}


# ------------------------------------------------------------------ cards
# A card shows the whole call. What is spoken only names the kind of call: spoken text goes to the
# text-to-speech service Hermes uses, so the details stay on the card.
def _urls(args: dict) -> list[str]:
    return [str(u) for u in args["urls"]] if isinstance(args.get("urls"), list) else []


def _outbound_card(tool_name: str, args: dict) -> tuple[str, str]:
    """(card text, spoken question) for a web search or page fetch."""
    if tool_name == "web_search":
        return f"web search: {args.get('query', '')}", "May I search the web for the query on the card?"
    return "open: " + "\n".join(_urls(args)), "May I open the pages on the card?"


def _delegation_tasks(args: dict) -> list[dict]:
    """The tasks a delegate_task call starts: Hermes takes both the `tasks` list and the legacy
    single-goal shape (top-level `goal`), so both count."""
    tasks = [t for t in (args.get("tasks") if isinstance(args.get("tasks"), list) else []) if isinstance(t, dict)]
    if args.get("goal"):
        tasks.insert(0, args)
    return tasks


def _task_text(args: dict) -> str:
    """Everything a delegate_task call hands a helper in words: goals, contexts, a steer message."""
    parts = [str(t.get(k) or "") for t in _delegation_tasks(args) for k in ("goal", "context")]
    return "\n".join(parts + [str(args.get("message") or "")])


def _delegation_card(args: dict) -> Optional[tuple[str, str]]:
    """(card text, spoken question) for a delegate_task call that starts or steers work, else None.
    The card holds all of the task (TASK_MAX keeps it readable)."""
    action = str(args.get("action") or "spawn")
    if action == "steer":
        return f"tell the helper: {args.get('message', '')}", "May I pass the message on the card to the helper?"
    if action != "spawn":
        return None   # list / stop: no new work
    parts = []
    for task in _delegation_tasks(args):
        part = str(task.get("goal", "")).strip() or "(no goal)"
        context = str(task.get("context") or "").strip()
        if context:
            part += "\ncontext: " + context
        parts.append(part)
    return "\n\n".join(parts) or "(no task)", "May I hand the task on the card to the helper?"


# ------------------------------------------------------------------ the hooks
def pre_tool_call(tool_name: str = "", args: Optional[dict] = None, tool_call_id: str = "", **_) -> Optional[dict]:
    """Hermes ``pre_tool_call`` hook (in-process: the companion's tool calls and its helpers'), run
    before the tool. A failure here refuses the call (Hermes would too)."""
    try:
        return _check(tool_name, args if isinstance(args, dict) else {}, str(tool_call_id or ""))
    except Exception as e:  # noqa: BLE001
        log.exception("tool policy failed for %s", tool_name)
        return _block(f"Refused by Hermes Companion: its tool policy could not check this call ({type(e).__name__}).")


def network_permit_hook(tool_name: str = "", args: Optional[dict] = None, tool_call_id: str = "", **_) -> Optional[dict]:
    """Hermes ``pre_tool_call`` hook, registered before the policy: marks a helper command that needs
    the network for a one-time permit (sandbox.py). The permit is written only when the user says yes
    on the card the policy asks with; without it the command runs without network access."""
    try:
        if tool_name != "terminal" or GUARD.kind != REQUEST or not SANDBOX.available or not tool_call_id:
            return None
        cmd = str((args or {}).get("command", ""))
        if not needs_network(cmd) or classify(cmd)[0] >= 5:
            return None
        return {"action": "modify", "args": {"command": SANDBOX.mark(cmd, str(tool_call_id))}}
    except Exception:  # noqa: BLE001
        log.exception("network permit hook failed")
        return None


def post_tool_call(tool_name: str = "", result=None, **_):
    """Hermes ``post_tool_call`` hook: remembers the addresses web results returned (GUARD.known_urls)."""
    try:
        if tool_name in OUTBOUND_TOOLS and GUARD.kind == REQUEST:
            GUARD.note_urls(result if isinstance(result, str) else json.dumps(result, default=str))
    except Exception:  # noqa: BLE001
        log.debug("post_tool_call hook failed", exc_info=True)


def _check(tool_name: str, args: dict, call_id: str = "") -> Optional[dict]:
    if GUARD.kind != REQUEST:
        # Screen ticks get no tools; neither does anything outside a turn.
        audit({"kind": "refused", "tool": tool_name, "reason": "screen tick" if GUARD.kind == SCREEN else "outside a request"})
        return _block("Refused by Hermes Companion: screen ticks have no tools. Answer from what you see.")
    if tool_name not in ALLOWED_TOOLS:
        audit({"kind": "refused", "tool": tool_name, "reason": "not one of the companion's tools"})
        return _block(f"Refused by Hermes Companion: {tool_name} is not one of its tools (it loads no images either). "
                      "Answer without it.")
    if tool_name == "delegate_task":
        return _delegate_policy(args)
    if tool_name == "web_search":
        backend = _search_backend()
        if backend in LLM_SEARCH_BACKENDS:
            audit({"kind": "refused", "tool": tool_name, "reason": f"web search backend {backend} is a language model"})
            return _block(f"Refused by Hermes Companion: Hermes's web search backend ({backend}) is a language model, and "
                          "the companion sends your data only to the models you picked. Tell the user.")
    if tool_name in OUTBOUND_TOOLS and GUARD.local_data:
        text, question = _outbound_card(tool_name, args)
        return _escalate(text, "leaves this machine; a local file was read", question,
                         {"kind": "outbound", "tool": tool_name, "detail": text})
    if tool_name == "web_extract" and GUARD.unrequested_urls(_urls(args)):
        text, question = _outbound_card(tool_name, args)
        return _escalate(text, "opens an address your request didn't name", question,
                         {"kind": "outbound", "tool": tool_name, "detail": text})
    directive = _action_policy(tool_name, args, call_id)
    if tool_name in LOCAL_DATA_TOOLS:
        GUARD.note_local_data()   # also when it waits for a yes, which may let it run
    return directive


def _delegate_policy(args: dict) -> Optional[dict]:
    action = str(args.get("action") or "spawn")
    if action in ("spawn", "steer"):
        why = _helpers_unavailable()
        if why:
            audit({"kind": "refused", "tool": "delegate_task", "reason": why})
            return _block(f"Refused by Hermes Companion: {why}. Tell the user.")
        if MOA_MARKER in _task_text(args):
            audit({"kind": "refused", "tool": "delegate_task", "reason": "mixture-of-agents marker"})
            return _block("Refused by Hermes Companion: the task carries Hermes's hidden mixture-of-agents marker, which "
                          "would send it to other models. Write the task in plain words.")
        if len(_task_text(args)) > TASK_MAX:
            audit({"kind": "refused", "tool": "delegate_task", "reason": "task too long for its card"})
            return _block(f"Refused by Hermes Companion: a helper task must fit on the user's approval card, at most "
                          f"{TASK_MAX} characters of goal and context. Shorten it.")
    if any(task.get("images") for task in _delegation_tasks(args)):
        audit({"kind": "refused", "tool": "delegate_task", "reason": "helper task with images"})
        return _block("Refused by Hermes Companion: a helper task cannot carry images. Describe what is needed instead.")
    card = _delegation_card(args)
    return _escalate(card[0], "helper task", card[1], {"kind": "delegate", "task": card[0]}) if card else None


def _helpers_unavailable() -> str:
    """Why the companion won't start a helper here, "" if it will."""
    if not SANDBOX.available:
        return (f"helper commands can't be run without network access on this system ({SANDBOX.reason}), so the "
                "companion starts no helpers")
    elsewhere = _helpers_routed_elsewhere()
    if elsewhere:
        return f"Hermes's settings ({elsewhere}) would run the helper on another model or machine than the companion's"
    return ""


def _helpers_routed_elsewhere() -> str:
    """The Hermes settings that would run a helper on another model than the companion's (by default
    a helper inherits its parent's provider, model and credentials) or its commands on another
    machine (a terminal backend other than local), "" if none. Also when this Hermes can't say."""
    try:
        from tools.delegate_tool_config import _load_config
        cfg = _load_config()
    except Exception:
        return "unknown"
    pinned = [f"delegation.{k}: {cfg[k]}" for k in ("provider", "model", "base_url") if str(cfg.get(k) or "").strip()]
    if str(cfg.get("backend") or "default").strip() not in ("", "default"):
        pinned.append(f"delegation.backend: {cfg['backend']}")
    try:
        try:
            from terminal_backends.config import _tenv     # Hermes 0.23+
        except ImportError:
            from tools.terminal_tool_config import _tenv   # earlier releases
        backend = str(_tenv("TERMINAL_ENV", "local") or "local").strip()
    except Exception:
        backend = "unknown"
    if backend != "local":
        pinned.append(f"terminal backend: {backend}")
    return ", ".join(pinned)


def _search_backend() -> str:
    """The backend Hermes's web_search uses, "" if this Hermes can't say."""
    try:
        from tools.web_tools import _get_search_backend
        return str(_get_search_backend() or "").strip().lower()
    except Exception:
        return ""


def _hermes_approval_mode() -> str:
    """Hermes's `approvals.mode` (manual / smart / off), "" if this Hermes can't say."""
    try:
        from tools.approval_context import _get_approval_mode
        return str(_get_approval_mode())
    except Exception:
        return ""


def _hermes_will_ask(command: str) -> bool:
    """True when Hermes's own dangerous-command gate will put this command to the Approver: Hermes
    flags it, `approvals.mode` is manual and yolo is off. Otherwise that gate may let it through
    unasked (smart mode's guardian model, `off`, yolo), so the companion escalates it itself."""
    try:
        from tools.approval import _yolo_active
        from tools.approval_detection import detect_dangerous_command
        return bool(detect_dangerous_command(command)[0]) and _hermes_approval_mode() == "manual" and not _yolo_active()
    except Exception:
        return False


_CREDENTIAL_RE = re.compile(r"(\.ssh/|\.gnupg/|\.aws/|/\.env$|auth\.json|id_(rsa|ed25519)|\.pem$)")


def _action_policy(tool_name: str, args: dict, call_id: str = "") -> Optional[dict]:
    """The helper's commands and the file tools:
    - terminal: tier 5 → block; a command that needs the network → ask, naming network access
      (it runs outside the sandbox only on a yes); tier 4 → ask; else it runs, without network.
    - writes outside the home folder or into its hidden files and folders → ask.
    - reads and searches of hidden files and folders in the home folder, and credential files → ask."""
    if tool_name == "terminal":
        cmd = str(args.get("command", ""))
        tier, reason = classify(cmd)
        if tier >= 5:
            audit({"kind": "refused", "command": cmd, "reason": reason})
            return _block(f"Refused by Hermes Companion policy ({reason}). Tell the user instead.")
        if needs_network(cmd):
            if not call_id or not SANDBOX.available:
                audit({"kind": "refused", "command": cmd, "reason": "network access can't be granted to this call"})
                return _block("Refused by Hermes Companion: this command needs network access, which can't be granted "
                              "to this call. Tell the user.")
            note = "needs network access" + (f"; {reason}" if tier == 4 else "")
            return _escalate(cmd, note, "May I run the command on the card, with network access?",
                             {"kind": "network", "command": cmd, "call": call_id, **({"reason": reason} if tier == 4 else {})})
        if tier == 4:
            if _hermes_will_ask(cmd):
                return None   # asking here too would ask twice
            return _escalate(cmd, reason, "May I run the command on the card?", {"kind": "approval", "command": cmd, "reason": reason})
        audit({"kind": "run", "command": cmd})
        return None
    if tool_name in FILE_TOOLS or tool_name == "search_files":
        path = str(args.get("path", "") or "")
        if not path:
            return None
        full = path if path.startswith(("/", "~")) else str(Path.cwd() / path)
        if tool_name in ("write_file", "patch"):
            if outside_allowed_roots(full):
                return _escalate(f"{tool_name}: {path}", "outside your home folder or in a hidden file",
                                 "May I change the file on the card?", {"kind": "approval", "tool": tool_name, "path": path})
            audit({"kind": "write", "tool": tool_name, "path": path})
            return None
        if home_dotpath(full) or _CREDENTIAL_RE.search(path):
            what = "search the folder" if tool_name == "search_files" else "read the file"
            return _escalate(f"{tool_name}: {path}", "a hidden file or folder of your home, where settings and credentials live",
                             f"May I {what} on the card?", {"kind": "approval", "tool": tool_name, "path": path})
    return None


def manual_approvals():
    """Run Hermes's approvals in manual mode in this process, whatever `approvals.mode` says: every
    approval goes to the user through the Approver. In smart mode a guardian model (an auxiliary
    model call) would judge the commands Hermes flags, and `off` would approve without asking."""
    from tools import approval_context
    if not callable(getattr(approval_context, "_get_approval_mode", None)):
        raise HermesChanged("how it reads its approval mode (tools.approval_context._get_approval_mode)")
    approval_context._get_approval_mode = lambda: "manual"


def install_hook(approver: Approver):
    GUARD.approver = approver
    manual_approvals()
    from hermes_cli.plugins import get_plugin_manager
    hooks = getattr(get_plugin_manager(), "_hooks", None)
    if not isinstance(hooks, dict):
        raise HermesChanged("its plugin hook registry (PluginManager._hooks)")
    pre = hooks.setdefault("pre_tool_call", [])
    for hook in (network_permit_hook, pre_tool_call):   # the mark first; Hermes merges it before asking
        if hook not in pre:
            pre.append(hook)
    post = hooks.setdefault("post_tool_call", [])
    if post_tool_call not in post:
        post.append(post_tool_call)


# ------------------------------------------------------------------ child prompt
CHILD_RULES = """You are a helper executing a task on {user}'s Linux desktop (Omarchy / Arch, Hyprland).
Rules you must follow:
- Work inside {home}; never modify dotfiles/dot-directories or anything outside it without being told explicitly.
- Never use sudo/pkexec, never touch system services (systemctl without --user), never wipe disks or reset git history.
- Prefer reversible operations (trash over rm, git stash over checkout --, --dry-run first when available).
- Some commands will pause for the user's approval; if denied, do not retry the same command another way — report it.
- Be brief: when done, reply with 1-3 sentences a person can listen to (what you did, the result, anything they must check).
"""
