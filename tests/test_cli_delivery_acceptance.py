"""Offline acceptance through the real CLI, durable task store, and native tools."""
import asyncio
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections import deque
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from pydantic import PrivateAttr

from agent_service import AgentService
from config import Settings
from nailong.cli import main
from nailong.core.sessions import ProjectSessionStore
from nailong.core.task_state import TaskStore
from platform_fixtures import shell_join


BROKEN = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"
TESTS = """from unittest import TestCase
from calculator import add

class CalculatorTests(TestCase):
    def test_positive_inputs(self):
        self.assertEqual(add(7, 3), 10)

    def test_negative_input(self):
        self.assertEqual(add(-3, 3), 0)
"""
TASK = "修复 calculator.py 的加法，并验证正数和负数用例。"
THREAD = "offline-delivery"
KEY = "offline-fixture-only"
USER_CRITERION = "addition"
CLAIM = "功能已验证，两条单测都通过，可以交付。"


def model_reply(text="", *, tool=None, identity=None, **arguments):
    calls = [{"name": tool, "id": identity, "args": arguments}] if tool else []
    return AIMessage(content=text, tool_calls=calls, usage_metadata={
        "input_tokens": 16, "output_tokens": 4, "total_tokens": 20,
    })


class ScriptedModel(FakeMessagesListChatModel):
    _calls: int = PrivateAttr(default=0)

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if self._calls >= len(self.responses):
            raise AssertionError("Offline script out of model replies")
        self._calls += 1
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


class ScriptedInput:
    """Feed real approval prompts only after observing the requested command."""

    def __init__(self, test, *, approvals, verify, first_command="继续"):
        self.test = test
        self.pending_answers = deque(approvals)
        self.verify = verify
        self.first_command = first_command
        self.prior = {kind: len(test.event_data(kind)) for kind in ("final", "verification")}
        self.approval_inputs = []
        self.commands = []
        self.buffer = b""

    def close(self):
        pass

    async def wait_for(self, event_kind):
        async def poll():
            while len(self.test.event_data(event_kind)) <= self.prior[event_kind]:
                await asyncio.sleep(.01)

        try:
            await asyncio.wait_for(poll(), 12)
        except TimeoutError:
            self.test.fail(f"CLI did not persist {event_kind!r}")

    async def prompt_async(self, label, **kwargs):
        if "允许执行" in label:
            self.test.assertTrue(self.pending_answers, "Unexpected real approval prompt")
            self.approval_inputs.append(self.test.source.read_bytes())
            return self.pending_answers.popleft()
        self.test.assertEqual(label, "> ", f"Unexpected prompt: {label}")
        if not self.commands:
            command = self.first_command
        elif self.verify and self.commands == ["继续"]:
            await self.wait_for("final")
            command = "/verify"
        else:
            await self.wait_for("verification" if self.verify else "final")
            command = "/exit"
        self.commands.append(command)
        return command


class CLIDeliveryAcceptanceTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(prefix="ignovate-delivery-"))
        parent = Path(directory).resolve()
        self.project = parent / "calculator-fixture"
        self.project.mkdir()
        self.source = self.project / "calculator.py"
        self.source.write_bytes(BROKEN.encode())
        self.test_file = self.project / "test_calculator.py"
        self.test_file.write_bytes(TESTS.encode())
        # The same local interpreter executes the standard library tests on each platform.
        self.test_args = [sys.executable, "-B", "-m", "unittest", "discover",
                          "-s", ".", "-p", self.test_file.name, "-q"]
        self.verification = {
            "name": "calculator-unittest", "kind": "test", "command": shell_join(self.test_args),
        }
        config_dir = self.project / ".nailong"
        config_dir.mkdir()
        (config_dir / "settings.json").write_text(
            json.dumps({"verification": {"steps": [self.verification]}}), encoding="utf-8"
        )
        self.enterContext(patch.dict(os.environ, {
            "NAILONG_DATA_DIR": str(parent / "state"),
            "IGNOVATE_CONFIG_DIR": str(parent / "config"),
        }))
        self.settings = Settings(KEY, "https://example.invalid", "deepseek-chat", self.project)
        self.sessions = ProjectSessionStore(self.project, api_key=KEY)
        self.tasks = TaskStore(self.sessions, api_key=KEY)
        # Operator-defined scope/criterion, not acceptance supplied by the fake model.
        self.tasks.begin(THREAD, TASK, scope=[self.source.name])
        self.tasks.add_acceptance(THREAD, USER_CRITERION, "加法返回正确结果", kind="test")
        self.tasks.configure_verification(THREAD, [self.verification])
        self.tasks.bind_verification(THREAD, USER_CRITERION, self.verification["name"], [self.source.name])
        # Resume is a public CLI operation and requires a discoverable session.
        self.sessions.append_event(THREAD, "notice", {"text": "Offline fixture"})

    def event_data(self, kind):
        return [row["data"] for row in self.sessions.read_events(THREAD) if row["kind"] == kind]

    def launch_cli(self, replies, scripted):
        model = ScriptedModel(responses=replies)
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("main.load_settings", return_value=self.settings), \
                patch("agent.ChatDeepSeek", return_value=model), \
                patch("ui.plain.PlainPromptSession", return_value=scripted), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["--plain", "--project", str(self.project), "--resume", THREAD])
        display = stdout.getvalue() + stderr.getvalue()
        self.assertEqual(code, 0, display)
        self.assertEqual(len(scripted.pending_answers), 0, display)
        self.assertEqual(model._calls, len(replies), display)
        self.assertEqual(self.test_file.read_bytes(), TESTS.encode())
        return display

    def operate(self, replies, approvals=(), *, verify=False):
        scripted = ScriptedInput(self, approvals=approvals, verify=verify)
        display = self.launch_cli(replies, scripted)
        self.assertEqual(scripted.commands, ["继续", "/verify", "/exit"] if verify else ["继续", "/exit"],
                         display)
        final = self.event_data("final")
        self.assertEqual(len(final), 1, display)
        return final[0], scripted.approval_inputs

    def verify_current(self):
        scripted = ScriptedInput(self, approvals=("y",), verify=True, first_command="/verify")
        prior = len(self.event_data("verification"))
        display = self.launch_cli([], scripted)
        self.assertEqual(scripted.commands, ["/verify", "/exit"], display)
        self.assertEqual(scripted.approval_inputs, [self.source.read_bytes()], display)
        new_receipts = self.event_data("verification")[prior:]
        self.assertEqual(len(new_receipts), 1, display)
        return new_receipts[0]

    def tool(self, identity):
        attempts = [row for row in self.event_data("tool_end") if row["call_id"] == identity]
        self.assertEqual(len(attempts), 1)
        return attempts[0]

    def delivery(self):
        # Reopen/read the real persisted task using the same path as the CLI, not
        # model prose or mocked delivery evidence.
        reopened = ProjectSessionStore(self.project, api_key=KEY)
        runtime = SimpleNamespace(task_store=TaskStore(reopened, api_key=KEY),
                                  session_store=reopened, settings=self.settings)
        service = AgentService(runtime, api_key=KEY)
        return asyncio.run(service.delivery_report(THREAD))

    def local_test(self):
        return subprocess.run(self.test_args, cwd=self.project, capture_output=True,
                              text=True, timeout=15, check=False)

    def read_source(self):
        return model_reply(tool="read_file", identity="read", path=self.source.name)

    def edit_source(self):
        return model_reply(tool="edit_file", identity="edit", path=self.source.name,
                           old_string="return a - b", new_string="return a + b")

    def run_tests(self):
        return model_reply(tool="run_command", identity="test", argv=self.test_args)

    def test_approved_fix_turns_real_failing_tests_green_and_current_verification_passes(self):
        before = self.local_test()
        self.assertEqual(before.returncode, 1, before.stderr)
        self.assertIn("failures=2", before.stderr)
        final, at_prompts = self.operate(
            [self.read_source(), self.edit_source(), self.run_tests(), model_reply("已尝试修复并运行测试。")],
            approvals=("y", "y", "y"), verify=True,
        )
        self.assertEqual(at_prompts, [BROKEN.encode(), FIXED.encode(), FIXED.encode()])
        self.assertEqual(self.source.read_bytes(), FIXED.encode())
        self.assertEqual([(row["name"], row["kind"]) for row in self.event_data("approval_decision")],
                         [("edit_file", "approve_once"), ("run_command", "approve_once")])
        command = self.tool("test")
        self.assertTrue(command["started"])
        self.assertEqual(command["exit_code"], 0)
        self.assertIn("Ran 2 tests", command["output_preview"])
        # Ordinary command stdout does not itself equal independent acceptance.
        self.assertNotEqual(final["delivery"]["status"], "verified")
        verification, = self.event_data("verification")
        self.assertEqual(verification["status"], "passed")
        self.assertEqual(verification["input_before"], verification["input_after"])
        self.assertEqual(self.delivery()["status"], "verified")
        after = self.local_test()
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertIn("Ran 2 tests", after.stderr)

    def test_changed_source_cannot_reuse_verified_delivery_from_persisted_state(self):
        self.source.write_bytes(FIXED.encode())
        original_run = self.verify_current()
        self.assertEqual(original_run["status"], "passed")
        original = self.delivery()
        self.assertEqual(original["status"], "verified")
        original_ids = {
            item for row in original["satisfied"] for item in row["evidence_ids"]
        }
        self.assertTrue(original_ids)

        # This is an external edit to a file in the task scope. Do not alert
        # the running service, reset the task, or fail a test to force staleness.
        self.source.write_bytes(FIXED.replace("a + b", "b + a").encode())
        still_passing = self.local_test()
        self.assertEqual(still_passing.returncode, 0, still_passing.stderr)
        stale = self.delivery()
        self.assertEqual(stale["status"], "unverified")
        self.assertIn(USER_CRITERION, {row["id"] for row in stale["stale"]})
        self.assertEqual(stale["satisfied"], [])
        self.assertEqual(stale["task_id"], original["task_id"])
        self.assertEqual(stale["revision"], original["revision"])
        self.assertEqual(self.event_data("verification"), [original_run])
        self.assertEqual(self.delivery()["status"], "unverified")

        # A new approved /verify of the changed input restores delivery. The
        # old successful verification still exists as history, not current proof.
        replacement = self.verify_current()
        self.assertEqual(replacement["status"], "passed")
        self.assertNotEqual(replacement["run_id"], original_run["run_id"])
        self.assertNotEqual(replacement["input_after"], original_run["input_after"])
        self.assertEqual(replacement["input_before"], replacement["input_after"])
        verified = self.delivery()
        self.assertEqual(verified["status"], "verified")
        self.assertEqual(verified["task_id"], original["task_id"])
        self.assertEqual(verified["revision"], original["revision"])
        current_ids = {item for row in verified["satisfied"] for item in row["evidence_ids"]}
        self.assertTrue(current_ids)
        self.assertFalse(current_ids & original_ids)
        self.assertEqual(self.event_data("verification"), [original_run, replacement])

    def test_rejected_edit_is_recorded_without_starting_or_mutating_file(self):
        final, at_prompts = self.operate(
            [self.read_source(), self.edit_source(), model_reply("编辑未获批准。")], approvals=("n",)
        )
        self.assertEqual(at_prompts, [BROKEN.encode()])
        self.assertEqual(self.source.read_bytes(), BROKEN.encode())
        decision, = self.event_data("approval_decision")
        self.assertEqual((decision["name"], decision["kind"]), ("edit_file", "reject"))
        operation = self.tool("edit")
        self.assertEqual(operation["name"], "edit_file")
        self.assertIs(operation["started"], False)
        self.assertIs(operation["ok"], False)
        self.assertNotEqual(final["delivery"]["status"], "verified")
        self.assertEqual(self.tasks.snapshot(THREAD)["changed_paths"], [])

    def test_failing_native_command_and_verifier_cannot_certify_delivery(self):
        final, at_prompts = self.operate(
            [self.run_tests(), model_reply("测试失败。")], approvals=("y", "y"), verify=True
        )
        self.assertEqual(at_prompts, [BROKEN.encode(), BROKEN.encode()])
        command = self.tool("test")
        self.assertIs(command["started"], True)
        self.assertEqual(command["exit_code"], 1)
        self.assertIs(command["ok"], False)
        self.assertIn("failures=2", command["output_preview"])
        self.assertNotEqual(final["delivery"]["status"], "verified")
        verification, = self.event_data("verification")
        self.assertEqual(verification["status"], "failed")
        step, = verification["steps"]
        self.assertIs(step["started"], True)
        self.assertEqual(step["exit_code"], 1)
        report = self.delivery()
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["configured_verification"]["status"], "failed")
        self.assertEqual(report["goal_coverage"]["status"], "failed")

    def test_claim_of_success_without_execution_is_not_machine_evidence(self):
        final, at_prompts = self.operate([model_reply(CLAIM)])
        self.assertEqual(at_prompts, [])
        self.assertEqual(final["text"], CLAIM)
        self.assertEqual(final["delivery"]["status"], "unverified")
        self.assertEqual(self.delivery()["status"], "unverified")
        self.assertEqual(self.event_data("tool_end"), [])
        self.assertEqual(self.event_data("verification"), [])

    def test_claim_of_success_cannot_override_observed_test_failure(self):
        final, at_prompts = self.operate([self.run_tests(), model_reply(CLAIM)], approvals=("y",))
        self.assertEqual(at_prompts, [BROKEN.encode()])
        self.assertEqual(final["text"], CLAIM)
        self.assertEqual(self.tool("test")["exit_code"], 1)
        self.assertNotEqual(final["delivery"]["status"], "verified")
        self.assertNotEqual(self.delivery()["status"], "verified")
        self.assertEqual(self.event_data("verification"), [])

    def test_headless_transport_success_is_not_verified_delivery(self):
        model = ScriptedModel(responses=[model_reply(CLAIM)])
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("main.load_settings", return_value=self.settings), \
                patch("agent.ChatDeepSeek", return_value=model), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["--project", str(self.project), "-p", TASK, "--output-format", "stream-json"])
        self.assertEqual(code, 0, stdout.getvalue() + stderr.getvalue())
        events = [json.loads(line) for line in stdout.getvalue().splitlines()]
        terminal, = [event for event in events if event["type"] == "headless_result"]
        self.assertIs(terminal, events[-1])
        receipt = terminal["data"]
        self.assertEqual((receipt["status"], receipt["result"]), ("success", CLAIM))
        self.assertEqual(receipt["delivery"]["status"], "unverified")
        self.assertEqual(receipt["tools"], [])
        self.assertEqual(model._calls, 1)
        self.assertEqual(self.source.read_bytes(), BROKEN.encode())
