"""actions.Approver / actions.decide: an answer counts only for the approval request it names.

Hermes is not needed: classify() is stubbed and the voice listener is a fake."""
import json
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "daemon"))

import actions  # noqa: E402

TIMEOUT = 1.0  # seconds an approval request waits in these tests


def until(cond, limit=3.0):
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    raise AssertionError("condition not reached")


class Harness:
    """An Approver wired to fakes. `voice` plans one answer per request: None for silence,
    or (delay, True/False)."""

    def __init__(self, voice=()):
        self.published, self.toasts, self.cancels = [], [], []
        self.voice = list(voice)
        self.approver = actions.Approver(toast=self.toast, speak=lambda text: None, listen_yes_no=self.listen,
                                         set_status=lambda status: None, publish=self.published.append)

    def toast(self, text, kind, note="", request=""):
        self.toasts.append({"text": text, "kind": kind, "request": request})

    def listen(self, timeout, cancel):
        self.cancels.append(cancel)
        plan = self.voice.pop(0) if self.voice else None
        if plan is None:
            cancel.wait(timeout)
            return None
        delay, answer = plan
        return None if cancel.wait(delay) else answer

    @property
    def pending(self):
        """What the daemon's state holds as `approval` now."""
        return self.published[-1] if self.published else None

    def request(self, command):
        """Start an approval request; return (its id, a function that waits for its verdict)."""
        before = len(self.published)
        verdict = {}
        thread = threading.Thread(target=lambda: verdict.setdefault("v", self.approver(command, "test")), daemon=True)
        thread.start()
        until(lambda: len(self.published) > before and self.pending)
        request = self.pending["id"]

        def result():
            thread.join(TIMEOUT + 2)
            return verdict["v"]
        return request, result


class ApprovalBinding(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.decision_file = Path(tmp.name) / "decision.json"
        for name, value in (("DECISION_FILE", self.decision_file), ("APPROVAL_TIMEOUT", TIMEOUT),
                            ("classify", lambda command: (4, "test")), ("audit", lambda entry: None)):
            patcher = mock.patch.object(actions, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_click_answers_its_own_request(self):
        h = Harness()
        request, result = h.request("rm -r ~/build")
        self.assertEqual(h.toasts[-1], {"text": "rm -r ~/build", "kind": "approval", "request": request})
        self.assertEqual(actions.decide(f"{request} yes", h.pending), "decided")
        self.assertEqual(result(), "once")
        self.assertIsNone(h.pending)

    def test_skip_denies(self):
        h = Harness()
        request, result = h.request("rm -r ~/build")
        actions.decide(f"{request} no", h.pending)
        self.assertEqual(result(), "deny")

    def test_late_answer_to_timed_out_request_does_not_approve_the_next(self):
        h = Harness()
        a, result_a = h.request("command A")
        self.assertEqual(result_a(), "deny")          # silence: A timed out
        b, result_b = h.request("command B")
        self.assertNotEqual(a, b)
        self.assertTrue(actions.decide(f"{a} yes", h.pending).startswith("stale"))   # A's card clicked late
        self.assertFalse(self.decision_file.exists())
        self.assertEqual(result_b(), "deny")          # B still needs its own answer

    def test_late_answer_to_voice_answered_request_does_not_approve_the_next(self):
        h = Harness(voice=[(0.1, True), None])
        a, result_a = h.request("command A")
        self.assertEqual(result_a(), "once")          # A answered by voice; its card is still up
        b, result_b = h.request("command B")
        self.assertTrue(actions.decide(f"{a} yes", h.pending).startswith("stale"))
        self.assertEqual(result_b(), "deny")

    def test_answer_naming_another_request_is_ignored(self):
        # One that slipped past decide(): A settled between the id check and the write.
        h = Harness()
        b, result_b = h.request("command B")
        self.decision_file.write_text(json.dumps({"request": "0123456789abcdef", "approve": True}))
        self.assertEqual(result_b(), "deny")

    def test_answer_without_request_is_ignored(self):
        # The pre-0.6.1 format: a bare boolean that would answer whatever was waiting.
        h = Harness()
        b, result_b = h.request("command B")
        self.decision_file.write_text(json.dumps({"approve": True}))
        self.assertEqual(result_b(), "deny")

    def test_settling_stops_the_voice_listener(self):
        h = Harness()
        request, result = h.request("command A")
        until(lambda: h.cancels)
        self.assertFalse(h.cancels[0].is_set())
        actions.decide(f"{request} yes", h.pending)
        self.assertEqual(result(), "once")
        self.assertTrue(h.cancels[0].is_set())

    def test_decide_needs_a_request_id(self):
        h = Harness()
        request, result = h.request("command A")
        for arg in ("yes", "run", f"{request}", f"{request} yes now"):
            with self.subTest(arg=arg):
                self.assertTrue(actions.decide(arg, h.pending).startswith("usage"))
        self.assertTrue(actions.decide("0123456789abcdef yes", h.pending).startswith("stale"))
        self.assertTrue(actions.decide(f"{request} yes", None).startswith("stale"))
        self.assertEqual(result(), "deny")


class PluginEscalationsShowTheirCard(unittest.TestCase):
    """The hook escalates with a card token; Hermes's gate then calls the Approver with a placeholder
    command and that message. The Approver shows the card, with the same binding as any request."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, value in (("DECISION_FILE", Path(tmp.name) / "decision.json"), ("APPROVAL_TIMEOUT", TIMEOUT),
                            ("audit", lambda entry: None), ("_hermes_gate_skips", lambda: False)):
            patcher = mock.patch.object(actions, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def escalate(self, h):
        directive = actions._escalate("web search: x", "leaves this machine", "May I search the web for: x?",
                                      {"kind": "outbound"})
        self.assertEqual(directive["action"], "approve")
        verdict = {}
        thread = threading.Thread(target=lambda: verdict.setdefault(
            "v", h.approver("<web_search> (plugin approval rule)", directive["message"])), daemon=True)
        thread.start()
        until(lambda: h.pending)
        return thread, verdict

    def test_the_card_is_shown_and_answered_by_its_own_id(self):
        h = Harness()
        thread, verdict = self.escalate(h)
        request = h.pending["id"]
        self.assertEqual(h.toasts[-1], {"text": "web search: x", "kind": "approval", "request": request})
        self.assertTrue(actions.decide("0123456789abcdef yes", h.pending).startswith("stale"))
        actions.decide(f"{request} yes", h.pending)
        thread.join(TIMEOUT + 2)
        self.assertEqual(verdict["v"], "once")
        self.assertIsNone(h.pending)

    def test_silence_is_no(self):
        h = Harness()
        thread, verdict = self.escalate(h)
        thread.join(TIMEOUT + 2)
        self.assertEqual(verdict["v"], "deny")

    def test_an_escalation_without_a_card_still_asks(self):
        # Another plugin's, or a card dropped: shown as Hermes passes it, never approved unasked.
        h = Harness()
        verdict = {}
        thread = threading.Thread(target=lambda: verdict.setdefault(
            "v", h.approver("<web_search> (plugin approval rule)", "companion-ask 0123456789ab: gone")), daemon=True)
        thread.start()
        until(lambda: h.pending)
        self.assertEqual(h.toasts[-1]["text"], "companion-ask 0123456789ab: gone")
        thread.join(TIMEOUT + 2)
        self.assertEqual(verdict["v"], "deny")


class SpokenAnswers(unittest.TestCase):
    """Only a standalone yes approves; anything with a no in it denies; the rest is no answer."""

    def test_parse_yes_no(self):
        for text in ("yes", "Yes.", "yes please", "Go ahead!", "do it", "run it", "approve", "yes, go ahead"):
            with self.subTest(text=text):
                self.assertIs(actions.parse_yes_no(text), True)
        for text in ("no", "No thanks", "don't", "stop", "cancel that", "yes, no wait", "okay no", "do not run it"):
            with self.subTest(text=text):
                self.assertIs(actions.parse_yes_no(text), False)
        for text in ("", "okay, wait, what does that do?", "yeah I'm not sure", "play the next video, okay",
                     "sure", "ok", "yes I think the build is broken", "hmm"):
            with self.subTest(text=text):
                self.assertIsNone(actions.parse_yes_no(text))

    def test_the_listener_tries_again_after_something_that_is_no_answer(self):
        heard = ["hmm, what is that?", "yes"]
        h = Harness()
        h.listen = lambda timeout, cancel: (time.sleep(0.6), actions.parse_yes_no(heard.pop(0)))[1]
        h.approver.listen_yes_no = h.listen
        with mock.patch.object(actions, "DECISION_FILE", Path(tempfile.mkdtemp()) / "d.json"), \
                mock.patch.object(actions, "APPROVAL_TIMEOUT", 3.0), \
                mock.patch.object(actions, "classify", lambda command: (4, "test")), \
                mock.patch.object(actions, "audit", lambda entry: None):
            self.assertEqual(h.approver("rm -r ~/build", "test"), "once")
        self.assertEqual(heard, [])


class SpokenQuestionsNameNoDetail(unittest.TestCase):
    """Spoken text goes to the text-to-speech service Hermes uses: the details stay on the card."""

    def test_hermess_own_gate_asks_generically(self):
        spoken = []
        h = Harness()
        h.approver.speak = spoken.append
        with mock.patch.object(actions, "DECISION_FILE", Path(tempfile.mkdtemp()) / "d.json"), \
                mock.patch.object(actions, "APPROVAL_TIMEOUT", 0.3), \
                mock.patch.object(actions, "classify", lambda command: (4, "test")), \
                mock.patch.object(actions, "audit", lambda entry: None):
            h.approver("cat ~/Documents/salary.txt | wc -l", "test")
        self.assertEqual(spoken, ["May I run the command on the card? Say yes or no."])
        self.assertEqual(h.toasts[-1]["text"], "cat ~/Documents/salary.txt | wc -l")


class NetworkPermits(unittest.TestCase):
    """A yes on a network card writes that call's one-time permit; a no drops its mark. Hermes's own
    command gate, when it asks about the same marked command, shows it without the mark and doesn't
    ask a second time."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sandbox = mock.Mock(permitted=lambda token: token == "a" * 32)
        for name, value in (("DECISION_FILE", Path(tmp.name) / "decision.json"), ("APPROVAL_TIMEOUT", TIMEOUT),
                            ("audit", lambda entry: None), ("_hermes_gate_skips", lambda: False),
                            ("SANDBOX", self.sandbox), ("classify", lambda command: (4, "test"))):
            patcher = mock.patch.object(actions, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def answer_card(self, approve):
        h = Harness(voice=[(0.05, approve)])
        directive = actions._escalate("git pull", "needs network access", "May I run the command on the card, with network access?",
                                      {"kind": "network", "command": "git pull", "call": "call_7"})
        return h.approver("<terminal> (plugin approval rule)", directive["message"])

    def test_yes_grants_that_calls_permit(self):
        self.assertEqual(self.answer_card(True), "once")
        self.sandbox.grant.assert_called_once_with("call_7")
        self.sandbox.discard.assert_not_called()

    def test_no_drops_the_mark(self):
        self.assertEqual(self.answer_card(False), "deny")
        self.sandbox.discard.assert_called_once_with("call_7")
        self.sandbox.grant.assert_not_called()

    def test_hermess_gate_on_a_permitted_command_does_not_ask_again(self):
        h = Harness()
        self.assertEqual(h.approver(f": hermes-companion-network {'a' * 32}; git pull", "flagged"), "once")
        self.assertEqual(h.toasts, [])

    def test_hermess_gate_shows_a_marked_command_without_its_mark(self):
        h = Harness()
        self.assertEqual(h.approver(f": hermes-companion-network {'b' * 32}; git pull", "flagged"), "deny")
        self.assertEqual(h.toasts[-1]["text"], "git pull")

    def test_a_command_cannot_fake_a_mark_to_skip_the_question(self):
        # Without a permit file (written only on a yes), a mark is just text: the gate still asks.
        h = Harness()
        self.assertEqual(h.approver(f"rm -r ~/x; : hermes-companion-network {'a' * 32}; ls", "flagged"), "deny")
        self.assertEqual(len(h.toasts), 1)


class TierFourAsksAPerson(unittest.TestCase):
    """A tier-4 command is escalated to Hermes's approval gate with its card, except when Hermes's own
    dangerous-command gate will ask the Approver itself (Hermes flags it, approvals.mode is manual,
    yolo is off). When Hermes's gates would let it through unasked (`off`, yolo), it is refused."""

    def hook(self, hermes_flags: bool, mode: str, yolo: bool = False):
        detection = types.ModuleType("tools.approval_detection")
        detection.detect_dangerous_command = lambda command: (hermes_flags, "flagged", "flagged")
        approval = types.ModuleType("tools.approval")
        approval._yolo_active = lambda: yolo
        tools = types.ModuleType("tools")
        tools.approval_detection, tools.approval = detection, approval
        guard = actions.ToolGuard()
        modules = {"tools": tools, "tools.approval_detection": detection, "tools.approval": approval}
        with mock.patch.dict(sys.modules, modules), \
                mock.patch.object(actions, "GUARD", guard), \
                mock.patch.object(actions, "classify", lambda command: (4, "dotfile")), \
                mock.patch.object(actions, "audit", lambda entry: None), \
                mock.patch.object(actions, "_hermes_approval_mode", lambda: mode), \
                guard.turn(actions.REQUEST):
            return actions.pre_tool_call("terminal", {"command": "cp /etc/hostname ~/.x"})

    def test_matrix(self):
        for flags in (True, False):
            for mode in ("smart", "manual", "off", ""):
                for yolo in (False, True):
                    with self.subTest(hermes_flags=flags, mode=mode, yolo=yolo):
                        directive = self.hook(flags, mode, yolo)
                        if flags and mode == "manual" and not yolo:
                            self.assertIsNone(directive)                    # Hermes's gate asks the Approver itself
                        elif mode in ("off", "") or yolo:
                            self.assertEqual(directive["action"], "block")  # nobody would be asked
                        else:
                            self.assertEqual(directive["action"], "approve")
                            card = actions._take_card(directive["message"])
                            self.assertEqual(card.text, "cp /etc/hostname ~/.x")
                            self.assertEqual(card.question, "May I run the command on the card?")


if __name__ == "__main__":
    unittest.main()
