"""Long-lived Hermes AIAgent wrapper for the companion.

Two roles:
  * vision   — sees the screenshot. If it is also the reasoning model, frames are
               attached natively to the persistent conversation (best path).
  * reasoning — owns the persistent conversation, decides whether to speak, answers
               voice/text requests. When it differs from the vision model, the
               vision model describes each frame in a stateless one-shot and the
               description is fed to the reasoning conversation as text.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import logging
import os
import re
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

HERMES_ROOT = Path(os.environ.get("HERMES_AGENT_DIR", Path.home() / ".hermes/hermes-agent"))
sys.path.insert(0, str(HERMES_ROOT))

from actions import GUARD, REQUEST, SCREEN, HermesChanged  # noqa: E402

log = logging.getLogger("companion.agent")

PROMPT_FILE = Path(__file__).with_name("prompt.md")
# Tools in the schema. Which may run is decided per call by the tool policy (actions.pre_tool_call):
# none on screen ticks; on requests, sending anything off the machine after a local read asks first.
# No image tools: Hermes may hand an image to an auxiliary vision model of another provider.
READ_ONLY_TOOLS = {"web_search", "web_extract", "read_file", "search_files"}
ACTION_TOOLS = READ_ONLY_TOOLS | {"delegate_task"}
KEEP_IMAGES = 3  # most recent frames kept in context; older ones are replaced by a stub
# The companion keeps its conversation short itself (_bound_history). Hermes's context compression
# stays off: it summarizes the conversation with an auxiliary model, which can belong to another
# provider than the one picked for the companion. Screen turns go first, then request turns, whole
# turns at a time, cut down to TRIM_TO of the limit so the prompt cache isn't broken on every turn.
MAX_SCREEN_TURNS = 120
HISTORY_BUDGET = 240_000   # characters, about 60k tokens; a kept frame counts IMAGE_CHARS
IMAGE_CHARS = 6_000
TRIM_TO = 0.75
# One turn at a time across the whole process, also across a rebuild (model, actions, language…
# changed) while the old agent's turn is still running: the tool policy reads the running turn's kind.
TURN_LOCK = threading.Lock()

DESCRIBE_PROMPT = (
    "You are the eyes of a desktop monitoring assistant. Describe this screenshot for a colleague "
    "who cannot see it, in at most 150 words of plain prose: the application and what the user is doing, "
    "any error messages, stack traces, warnings, dialogs, failing checks, merge conflicts, "
    "meeting/notification banners, and anything a helpful colleague glancing over the shoulder "
    "would point out. If a secret (API key, token, password, private key) is visible, say what kind it is "
    "and where (file, line), but never copy any part of its value. Quote error messages and file:line "
    "verbatim. No preamble, no markdown."
)

REDACTED = "[redacted secret]"
# Backstop for the prompts' "never repeat a secret" rule, applied to everything the models write
# before it reaches the conversation, toasts, state.json, the journal or TTS. Screenshots are not altered.
_SECRET_RE = re.compile(
    r"\b(?:sk-(?:ant-)?[\w-]{16,}|gh[pousr]_\w{20,}|github_pat_\w{20,}|xox[abpr]-[\w-]{10,}"
    r"|AKIA[0-9A-Z]{16}|AIza[\w-]{30,}|eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{10,})"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----(?:\s*[A-Za-z0-9+/=]{40,})*(?:\s*-----END [A-Z ]*PRIVATE KEY-----)?"
)
# `NAME=value` / `name: value` (.env, YAML, JSON, URLs) whose name *ends* in key/token/password…,
# so `KeyError: …` and `MAX_TOKENS=…` are left alone. The name is kept, the value is masked.
_ASSIGNED_SECRET_RE = re.compile(
    r"(\b[\w-]*(?:key|secret|token|password|passwd|pwd|pass)[\"'`]?\s*[=:]\s*[\"'`]?)"
    r"(?!\[redacted)[^\s\"'`,;]{6,}",
    re.I,
)


def _redact(text: str) -> str:
    text = _ASSIGNED_SECRET_RE.sub(lambda m: m.group(1) + REDACTED, text)
    return _SECRET_RE.sub(REDACTED, text)

# Neutral default, used when companion.json sets no "user_context".
_DEFAULT_USER_CONTEXT = "{{USER}} is a developer."


def _user_context(user_context: str) -> str:
    """Free-text description of the user/environment injected near the top of the system
    prompt, so anyone can describe who they are and how they work without editing prompt.md.
    Empty/unset falls back to a neutral default."""
    user_context = (user_context or "").strip()
    return user_context or _DEFAULT_USER_CONTEXT


def _language_rule(language: str) -> str:
    """Reply-language instruction, shared by the system prompt and every per-turn nudge.

    "auto" (default) keeps the companion's spirit language-agnostic: it follows whichever
    language {{USER}} actually used, so nothing has to be configured for the common case
    and nothing here hardcodes a single language. A fixed value pins every reply instead —
    useful when the user always addresses it in a language other than English but the vision
    model's screen narration or transcription occasionally slips into English.
    """
    language = (language or "auto").strip()
    if language.lower() in ("", "auto", "user", "match"):
        return "Reply in the language {{USER}} addressed you in — match their language, don't translate it."
    return "Reply in " + language + ", regardless of the language {{USER}} addressed you in."


@dataclass
class ModelSpec:
    provider: str
    model: str
    effort: str = "low"
    thinking: bool = True

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.model}"


def _extract_json(text: str) -> Optional[dict]:
    if not text:
        return None
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        try:
            return json.loads(m.group(0).split("```")[0])
        except Exception:
            return None


_REQUEST_TAGS = ("[VOICE REQUEST", "[TEXT REQUEST")


def _text_of(msg: dict) -> str:
    c = msg.get("content")
    if isinstance(c, list):
        return " ".join(p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") == "text")
    return c if isinstance(c, str) else ""


def _drop_screen_turns(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only voice/text request turns: the user message plus the assistant and tool messages
    after it. Screen ticks (frames, descriptions, window titles, observations) and anything
    unrecognised, such as Hermes' compaction summaries, are dropped. Whole turns go, so a tool
    call is never separated from its result."""
    out, keep = [], False
    for m in history:
        if m.get("role") == "user":
            keep = _text_of(m).lstrip().startswith(_REQUEST_TAGS)
        if keep:
            out.append(m)
    return out


def _make_agent(spec: ModelSpec, user_name: str, system_prompt: str, tools: bool, max_iterations: int,
                actions: bool = False, sees: bool = False):
    from run_agent import AIAgent

    # Children inherit the parent's toolsets, so the action agent must carry terminal+file
    # itself; its own schema is then trimmed back to ACTION_TOOLS below.
    toolsets = ["web", "file"] + (["terminal", "delegation"] if actions else [])
    agent = AIAgent(
        model=spec.model,
        provider=spec.provider,
        enabled_toolsets=toolsets if tools else [],
        quiet_mode=True,
        skip_context_files=True,
        skip_memory=True,
        skip_background_review=True,
        reasoning_config={"enabled": bool(spec.thinking), "effort": spec.effort},
        max_iterations=max_iterations,
        platform="companion",
        user_name=user_name,
        ephemeral_system_prompt=system_prompt,
    )
    allowed = ACTION_TOOLS if actions else READ_ONLY_TOOLS
    agent.tools = [t for t in (agent.tools or []) if tools and t["function"]["name"] in allowed]
    agent.valid_tool_names = {t["function"]["name"] for t in agent.tools}
    _no_compression(agent)
    _no_fallback(agent)
    _own_images_only(agent, sees)
    return agent


def _require(obj, name: str, what: str):
    """The setting or function the companion is about to switch off must exist: on a Hermes where
    it was renamed, switching it off would silently do nothing."""
    if not hasattr(obj, name):
        raise HermesChanged(what)


def _no_compression(agent):
    """No context compression or micro-compaction (see MAX_SCREEN_TURNS): no auxiliary summary call.
    compression_enabled also stops the summaries Hermes 1.x prepares in the background; that Hermes
    has no micro-compaction left to switch off."""
    _require(agent, "compression_enabled", "its context compression switch (AIAgent.compression_enabled)")
    agent.compression_enabled = False
    compressor = getattr(agent, "context_compressor", None)
    if hasattr(compressor, "_micro_compact"):
        _require(compressor, "_micro_compact_enabled", "its micro-compaction switch (_micro_compact_enabled)")
        compressor._micro_compact_enabled = False


def _no_fallback(agent):
    """No fallback provider: when its model fails, the agent stops instead of moving the conversation
    to another provider or model."""
    _require(agent, "_fallback_chain", "its fallback chain (AIAgent._fallback_chain)")
    agent._fallback_chain = []
    agent._fallback_model = None
    agent._fallback_index = 0


IMAGE_WITHHELD = "[image not shown: Hermes Companion sends images only to the vision model you picked]"


def _own_images_only(agent, sees: bool):
    """Images go to this agent's own model or nowhere. When Hermes doesn't know that a model takes
    images (models.dev has no entry for it, or can't be reached), it has an auxiliary vision model,
    which can belong to another provider, describe each image instead. Here that description is a
    placeholder, and an agent the companion sends frames to (`sees`: its vision model, checked
    against the catalog at startup) gets them natively."""
    _require(agent, "_describe_image_for_anthropic_fallback",
             "how it turns images into text for models without vision (_describe_image_for_anthropic_fallback)")
    _require(agent, "_model_supports_vision", "its vision check (_model_supports_vision)")
    agent._describe_image_for_anthropic_fallback = lambda image_url, role="user": IMAGE_WITHHELD
    if sees:
        agent._model_supports_vision = lambda: True


def _route(agent) -> tuple:
    return (getattr(agent, "provider", None), getattr(agent, "model", None),
            str(getattr(agent, "base_url", "") or "").rstrip("/"), getattr(agent, "acp_command", None))


def contain_helpers():
    """Helpers (delegate_task) are Hermes agents too. Build them on the companion's own route, with no
    context compression and no fallback provider: Hermes would give a helper `delegation.fallback_providers`
    (or its parent's chain) and switch to it when the model fails, or bind it there at once when the
    model can't be reached. A helper that would still run anywhere else is refused (ValueError, which
    Hermes returns to the model as the hand-over's error)."""
    from tools import delegate_tool
    build = delegate_tool._build_child_agent
    if getattr(build, "companion_contained", False):
        return

    runtime = getattr(delegate_tool, "_resolve_child_runtime", None)
    if runtime is not None and not getattr(runtime, "companion_contained", False):
        def _resolve_child_runtime(*args, **kwargs):
            rt = runtime(*args, **kwargs)
            rt["fallback_model"] = None   # the helper is built without a fallback chain
            return rt
        _resolve_child_runtime.companion_contained = True
        delegate_tool._resolve_child_runtime = _resolve_child_runtime

    def _build_child_agent(*args, **kwargs):
        parent = kwargs.get("parent_agent")
        child = build(*args, **kwargs)
        try:
            _no_compression(child)
            _no_fallback(child)
            _own_images_only(child, sees=False)
            refusal = None
        except HermesChanged as e:
            refusal = f"Refused by Hermes Companion: {e} Tell the user."
        if refusal is None and (parent is None or getattr(child, "_fallback_activated", False) or _route(child) != _route(parent)):
            refusal = (f"Refused by Hermes Companion: the helper would run on {getattr(child, 'model', '?')} via "
                       f"{getattr(child, 'provider', '?')}, not on the companion's model. Tell the user.")
        if refusal:
            with contextlib.suppress(Exception):
                child.close()
            raise ValueError(refusal)
        return child
    _build_child_agent.companion_contained = True
    delegate_tool._build_child_agent = _build_child_agent


def route_helper_approvals(approver):
    """Hermes gives a helper's worker thread the approval callback `delegation.subagent_auto_approve`
    picks: deny every flagged command, or approve it without asking. In this process the user can
    answer through the card and voice, so a helper's flagged commands come to the approver like the
    companion's own. Hermes's child runner imports the getter by name (from tools.delegate_tool before
    Hermes 0.23, from agent.subagents.config since), so every module holding it gets the replacement."""
    from tools import delegate_tool_config
    _require(delegate_tool_config, "_get_subagent_approval_callback",
             "how it picks a helper's approval callback (_get_subagent_approval_callback)")
    for runner in ("agent.subagents.child_run", "tools.delegate_tool_child_run", "tools.delegate_tool"):
        with contextlib.suppress(ImportError):
            importlib.import_module(runner)   # loaded now, so the sweep below reaches its reference
    original = delegate_tool_config._get_subagent_approval_callback

    def _get_subagent_approval_callback():
        return approver
    _get_subagent_approval_callback.companion_routed = True
    _rebind({id(original): (original, _get_subagent_approval_callback)})


def _aux_refusal(name: str, is_async: bool):
    def refuse(*args, **kwargs):
        task = kwargs.get("task") or (args[0] if args and isinstance(args[0], str) else "")
        log.warning("refused an auxiliary model call (%s, task %s)", name, task or "?")
        if name.startswith("get_"):
            return None, None   # "no auxiliary model configured": callers skip the feature
        raise RuntimeError(f"Refused by Hermes Companion: Hermes's auxiliary model ({task or name}) is off here; the "
                           "companion sends your data only to the models you picked.")

    async def arefuse(*args, **kwargs):
        return refuse(*args, **kwargs)
    fn = arefuse if is_async else refuse
    fn.companion_refused = True
    return fn


def _no_auxiliary_calls():
    """No auxiliary model calls in this process. Hermes has an auxiliary client for side tasks
    (summaries, image descriptions, approval judgments, mixture-of-agents…) that can use another
    provider than the one picked for the companion. The routes known to reach it are closed one by
    one; this closes the client itself, so a route nobody found yet fails instead of sending.
    Callers that bound a reference already (``from agent.auxiliary_client import call_llm``) get
    the refusal too."""
    import agent.auxiliary_client as aux
    for name in ("call_llm", "async_call_llm"):
        _require(aux, name, f"its auxiliary model client (agent.auxiliary_client.{name})")
    if getattr(aux.call_llm, "companion_refused", False):
        return
    replaced = {}
    for name in ("call_llm", "async_call_llm", "get_text_auxiliary_client", "get_async_text_auxiliary_client"):
        fn = getattr(aux, name, None)
        if callable(fn):
            replaced[id(fn)] = (fn, _aux_refusal(name, asyncio.iscoroutinefunction(fn)))
            setattr(aux, name, replaced[id(fn)][1])
    _rebind(replaced)


def _rebind(replaced: dict):
    """Swap every module-level reference to a replaced function for its replacement."""
    for mod in list(sys.modules.values()):
        attrs = getattr(mod, "__dict__", None)
        if not isinstance(attrs, dict):
            continue
        for key, value in list(attrs.items()):
            hit = replaced.get(id(value))
            if hit is not None and hit[0] is value:
                with contextlib.suppress(Exception):
                    setattr(mod, key, hit[1])


def _no_moa_turns():
    """Hermes runs a user message that starts with its hidden mixture-of-agents marker through other
    models. The tool policy refuses helper tasks that carry it; here the marker is not decoded at
    all, so it stays plain text. (Hermes 1.x has no such marker.)"""
    try:
        from hermes_cli import moa_config
    except ImportError:
        return   # no mixture-of-agents in this Hermes
    decode = getattr(moa_config, "decode_moa_turn", None)
    if callable(decode) and not getattr(decode, "companion_refused", False):
        def decode_moa_turn(message):
            return message, None
        decode_moa_turn.companion_refused = True
        moa_config.decode_moa_turn = decode_moa_turn
        _rebind({id(decode): (decode, decode_moa_turn)})


def _no_native_search():
    """With some providers (xAI, OpenAI Codex) Hermes can swap web_search for the provider's own
    server-side search, which the tool policy never sees. Keep it a tool call the policy checks."""
    try:
        from agent.transports import codex
    except ImportError:
        return
    for name in ("_xai_prefers_native_web_search", "_openai_prefers_native_web_search"):
        if hasattr(codex, name):
            setattr(codex, name, lambda: False)


def keep_data_on_picked_models():
    """In-process Hermes settings that keep the companion's data on the models picked for it. Call
    before any agent is built; raises HermesChanged when this Hermes lacks what they rely on."""
    _no_auxiliary_calls()
    _no_moa_turns()
    _no_native_search()
    contain_helpers()


def _split_turns(history: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Whole turns: each user message with the assistant and tool messages after it."""
    turns: list[list[dict[str, Any]]] = []
    for m in history:
        if m.get("role") == "user" or not turns:
            turns.append([])
        turns[-1].append(m)
    return turns


def _is_request_turn(turn: list[dict[str, Any]]) -> bool:
    return turn[0].get("role") == "user" and _text_of(turn[0]).lstrip().startswith(_REQUEST_TAGS)


def _size(msg: dict[str, Any]) -> int:
    c = msg.get("content")
    size = len(c) if isinstance(c, str) else 0
    if isinstance(c, list):
        for part in c:
            if isinstance(part, dict):
                size += IMAGE_CHARS if part.get("type") in ("image_url", "image") else len(str(part.get("text", "")))
    if msg.get("tool_calls"):
        size += len(json.dumps(msg["tool_calls"], default=str))
    return size


def _bound_history(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The history cut to MAX_SCREEN_TURNS screen turns and HISTORY_BUDGET characters, dropping the
    oldest screen turns first, then the oldest request turns, never the newest turn."""
    turns = _split_turns(history)
    sizes = [sum(_size(m) for m in t) for t in turns]
    screen = [i for i, t in enumerate(turns) if not _is_request_turn(t)]
    if len(screen) <= MAX_SCREEN_TURNS and sum(sizes) <= HISTORY_BUDGET:
        return history
    drop: set[int] = set()
    if len(screen) > MAX_SCREEN_TURNS:
        drop.update(screen[:len(screen) - int(MAX_SCREEN_TURNS * TRIM_TO)])
    total = sum(size for i, size in enumerate(sizes) if i not in drop)
    if total > HISTORY_BUDGET:
        requests = [i for i in range(len(turns)) if i not in screen]
        for i in [i for i in screen if i not in drop] + requests:
            if total <= HISTORY_BUDGET * TRIM_TO:
                break
            if i != len(turns) - 1:
                drop.add(i)
                total -= sizes[i]
    log.info("history trimmed: %d of %d turns dropped (%d screen, %d request)", len(drop), len(turns),
             len(drop & set(screen)), len(drop - set(screen)))
    return [m for i, t in enumerate(turns) if i not in drop for m in t]


class CompanionAgent:
    def __init__(self, vision: ModelSpec, reasoning: Optional[ModelSpec], user_name: str,
                 actions: bool = False, language: str = "auto", user_context: str = ""):
        self.user_name = user_name
        self.language_rule = _language_rule(language).replace("{{USER}}", user_name)
        # {{USER}} inside the resolved user-context text (default or custom) must expand to
        # the real name too, so replace {{USER}} first, then splice in {{USER_CONTEXT}}.
        resolved_context = _user_context(user_context).replace("{{USER}}", user_name)
        self.system_prompt = (PROMPT_FILE.read_text()
                               .replace("{{USER}}", user_name)
                               .replace("{{LANGUAGE_RULE}}", self.language_rule)
                               .replace("{{USER_CONTEXT}}", resolved_context))
        self.history: list[dict[str, Any]] = []
        self._lock = TURN_LOCK  # one turn at a time; held for the whole model call
        self._hist_lock = threading.Lock()  # guards history + _epoch; never held during a model call
        self._epoch = 0  # bumped by forget(); a turn that started before it is discarded
        self.vision = vision
        self.reasoning = reasoning or vision
        self.split = reasoning is not None and reasoning.key != vision.key
        self.actions = actions
        # Frames go to the reasoning agents in native mode (there they are the vision model), to the
        # eyes in split mode.
        self.agent = _make_agent(self.reasoning, user_name, self.system_prompt, tools=True, max_iterations=6,
                                 sees=not self.split)
        # Request-only twin with delegate_task. Separate instance so screen ticks never get its
        # schema (and keep their prompt cache); it shares `history` by reference at call time.
        self.actor = _make_agent(self.reasoning, user_name, self.system_prompt, tools=True, max_iterations=10, actions=True,
                                 sees=not self.split) if actions else None
        self.eyes = _make_agent(self.vision, user_name, DESCRIBE_PROMPT, tools=False, max_iterations=1, sees=True) if self.split else None
        log.info(
            "agent ready: reasoning=%s (effort=%s thinking=%s) vision=%s%s tools=%s",
            self.reasoning.key, self.reasoning.effort, self.reasoning.thinking, self.vision.key,
            " [split]" if self.split else " [native]", sorted(self.agent.valid_tool_names),
        )

    # ------------------------------------------------------------------ helpers
    def _prune_images(self):
        seen = 0
        for msg in reversed(self.history):
            if msg.get("role") != "user" or not isinstance(msg.get("content"), list):
                continue
            if not any(p.get("type") in ("image_url", "image") for p in msg["content"]):
                continue
            seen += 1
            if seen > KEEP_IMAGES or self.split:
                msg["content"] = [p for p in msg["content"] if p.get("type") == "text"] or [{"type": "text", "text": "[earlier screen frame omitted]"}]
                msg["content"].append({"type": "text", "text": "[screen frame omitted to save context]"})

    def _turn(self, content: Any, kind: str, agent=None, request: str = "") -> str:
        """One model turn. `kind` (SCREEN or REQUEST) is what the tool policy checks each tool call
        against: a screen tick may call none."""
        agent = agent or self.agent
        with self._lock, GUARD.turn(kind, request):
            # No later turn consumes a detached delegate_task result here, so declare the
            # session stateless: Hermes then runs children synchronously and the helper's
            # result comes back inside this very turn (ContextVar → must be set per thread).
            try:
                from gateway.session_context import declare_stateless_channel
                declare_stateless_channel()
            except Exception:
                pass
            with self._hist_lock:
                self._prune_images()
                self.history = _bound_history(self.history)
                epoch, history = self._epoch, self.history
            result = agent.run_conversation(content, system_message=self.system_prompt, conversation_history=history)
            with self._hist_lock:
                if self._epoch != epoch:
                    return ""  # forget() ran during this turn: its content and reply were forgotten too
                self.history = [m for m in (result.get("messages") or history) if m.get("role") != "system"]
            return (result.get("final_response") or "").strip()

    def _describe(self, image_data_url: str) -> str:
        """Stateless one-shot on the vision model."""
        parts = [{"type": "text", "text": "Describe this screenshot."}, {"type": "image_url", "image_url": {"url": image_data_url}}]
        result = self.eyes.run_conversation(parts, system_message=DESCRIBE_PROMPT, conversation_history=[])
        # Redacted before it enters the reasoning conversation, where it would be re-sent every turn.
        return _redact((result.get("final_response") or "").strip())

    # ------------------------------------------------------------------ API
    def adopt_history(self, old: "CompanionAgent"):
        """Continue `old`'s conversation after a rebuild (model, actions, language… changed).

        The history is sent to the reasoning provider, so a new one gets only the request
        turns: it must not receive frames, descriptions or titles captured for another."""
        self.history = list(old.history)
        if self.reasoning.provider != old.reasoning.provider:
            kept = _drop_screen_turns(self.history)
            log.info("reasoning provider %s -> %s: screen history not carried over (%d of %d messages kept)",
                     old.reasoning.provider, self.reasoning.provider, len(kept), len(self.history))
            self.history = kept

    def forget(self):
        """Drop the whole conversation. Does not wait for a turn in flight; that turn is discarded."""
        with self._hist_lock:
            self._epoch += 1
            self.history = []
        GUARD.forget()

    def observe(self, text: str, image_data_url: Optional[str]) -> dict:
        """Feed one perception tick. Returns {observation, should_speak, urgency, text}."""
        if image_data_url and self.split:
            try:
                desc = self._describe(image_data_url)
            except Exception:
                log.exception("vision describe failed")
                desc = "(vision model failed to describe the frame)"
            content: Any = text.replace("(screenshot attached)", "") + f"\n[SCREEN DESCRIPTION by {self.vision.model}]\n{desc}"
        elif image_data_url:
            content = [{"type": "text", "text": text}, {"type": "image_url", "image_url": {"url": image_data_url}}]
        else:
            content = text
        raw = self._turn(content, SCREEN)
        data = _extract_json(raw) or {}
        return {
            # Redact before truncating, so a key cut at the limit is still recognised.
            "observation": _redact(str(data.get("observation", "")))[:500],
            "should_speak": bool(data.get("should_speak", False)),
            "urgency": str(data.get("urgency", "low")),
            "text": _redact(str(data.get("text", "")).strip()),
        }

    def ask(self, transcript: str, source: str = "voice") -> str:
        """Voice or typed request from the user. Returns plain spoken reply."""
        tag = "VOICE REQUEST" if source == "voice" else "TEXT REQUEST"
        msg = (
            f"[{tag} from {self.user_name}]\n{transcript}\n\n"
            f"Reply in plain spoken prose (no JSON, no markdown, no lists), 1-4 sentences unless "
            f"more is truly needed. {self.language_rule}"
        )
        return _redact(self._turn(msg, REQUEST, agent=self.actor if self.actions else None, request=transcript))
