"""Public receipts faithfully report turn outcomes even when usage cannot be read."""
import asyncio
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from agent_service import TurnEvent, TurnRecursionLimitError
from config import Settings
from headless import run_print
from nailong.cli import main as cli_main


KEY = "fixture-secret-never-a-real-key"
OBSERVED = {"input_tokens": 20, "output_tokens": 5, "cache_hit_tokens": 4, "total_tokens": 25}
CUMULATIVE = {"input_tokens": 44, "output_tokens": 16, "cache_hit_tokens": 7, "total_tokens": 60}
DELIVERY = {"status": "verified", "evidence": ["fake evidence supplied by test fixture"]}


class OfflineService:
    def __init__(self, *, usage_error=None, turn_error=None, delivery=None, started=None):
        self.turn_error = turn_error
        self.delivery = delivery
        self.started = started
        self.get_usage_summary = Mock(
            side_effect=usage_error,
            return_value={"last_turn": {"turn_id": "fixture"}, "cumulative": dict(CUMULATIVE)},
        )
        self.delivery_report = AsyncMock(return_value=delivery)
        self.thread_id = None
        self.stream_closed = False

    async def stream_turn(self, _message, config, **_kwargs):
        self.thread_id = config["configurable"]["thread_id"]
        try:
            yield TurnEvent("usage", dict(OBSERVED))
            if self.started is not None:
                self.started.set()
                await asyncio.Event().wait()
            if self.turn_error:
                raise self.turn_error
            yield TurnEvent("final", {"text": f"result {KEY}", "delivery": self.delivery})
        finally:
            self.stream_closed = True


class HeadlessReceiptTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings = Settings(KEY, "https://example.invalid", "fixture", Path(directory.name))
        self.factory = SimpleNamespace(aclose=AsyncMock(), close=Mock())
        runtime = SimpleNamespace(_nailong_runtime_factory=self.factory)
        self.enterContext(patch("headless.create_agent_runtime", return_value=runtime))

    def setup_invocation(self, service):
        return patch("headless.AgentService", return_value=service), io.StringIO(), io.StringIO()

    def read_receipt(self, output, mode):
        self.assertNotIn(KEY, output)
        records = [json.loads(line) for line in output.splitlines()]
        if mode == "json":
            self.assertEqual(len(records), 1)
            return records[0]

        receipts = [record for record in records if record["type"] == "headless_result"]
        self.assertEqual(len(receipts), 1)
        self.assertIs(receipts[0], records[-1])
        return receipts[0]["data"]

    async def invoke(self, service, mode):
        service_patch, stdout, stderr = self.setup_invocation(service)
        with service_patch:
            code = await run_print(self.settings, "check project", output_format=mode,
                                   stdout=stdout, stderr=stderr)
        self.assertEqual(stderr.getvalue(), "")
        body = self.read_receipt(stdout.getvalue(), mode)
        self.assertEqual(body["session_id"], service.thread_id)
        return code, body

    async def test_success_without_storage_error_preserves_canonical_usage(self):
        for mode in ("json", "stream-json"):
            with self.subTest(mode=mode):
                service = OfflineService(delivery=DELIVERY)
                code, body = await self.invoke(service, mode)
                self.assertEqual((code, body["status"]), (0, "success"))
                self.assertIsNone(body["error"])
                self.assertEqual(body["result"], "result [密钥已隐藏]")
                self.assertEqual(body["delivery"], DELIVERY)
                self.assertEqual(body["usage"], CUMULATIVE)
                self.assertEqual(body["usage_details"]["cumulative"], CUMULATIVE)
                self.assertNotIn("usage_warning", body)
                service.get_usage_summary.assert_called_once_with(service.thread_id)

    async def test_storage_error_preserves_verified_delivery_and_only_observed_usage(self):
        for mode in ("json", "stream-json"):
            for cls in (OSError, UnicodeError):
                with self.subTest(mode=mode, error=cls.__name__):
                    service = OfflineService(usage_error=cls(f"unreadable {KEY}"), delivery=DELIVERY)
                    code, body = await self.invoke(service, mode)
                    self.assertEqual((code, body["status"]), (0, "success"))
                    self.assertEqual(body["delivery"], DELIVERY)
                    self.assertEqual(body["result"], "result [密钥已隐藏]")
                    self.assertEqual(body["usage"], OBSERVED)
                    self.assertIsNone(body["usage_details"])
                    self.assertIsNone(body["error"])
                    self.assertTrue(body["usage_warning"])
                    self.assertNotIn("unreadable", body["usage_warning"])

    async def test_usage_failure_does_not_mask_engine_error_or_change_exit_code(self):
        cases = ((RuntimeError, "error", 1), (TurnRecursionLimitError, "turn_limit", 2))
        for mode in ("json", "stream-json"):
            for cls, status, exit_code in cases:
                with self.subTest(mode=mode, error=cls.__name__):
                    service = OfflineService(usage_error=OSError(f"file {KEY}"),
                                             turn_error=cls(f"engine {KEY}"))
                    code, body = await self.invoke(service, mode)
                    self.assertEqual((code, body["status"]), (exit_code, status))
                    self.assertIn("engine [密钥已隐藏]", body["error"])
                    self.assertEqual(body["usage"], OBSERVED)
                    self.assertIsNone(body["delivery"])
                    self.assertTrue(body["usage_warning"])

    async def test_async_cancellation_still_joins_cleanup_without_a_success_receipt(self):
        started = asyncio.Event()
        service = OfflineService(started=started)
        service_patch, stdout, stderr = self.setup_invocation(service)
        with service_patch:
            operation = asyncio.create_task(run_print(self.settings, "check project",
                output_format="stream-json", stdout=stdout, stderr=stderr))
            try:
                await asyncio.wait_for(started.wait(), 3)
            finally:
                operation.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await operation
        self.assertTrue(service.stream_closed)
        self.factory.aclose.assert_awaited_once()
        self.factory.close.assert_called_once()
        service.get_usage_summary.assert_not_called()
        events = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual([event["type"] for event in events], ["usage"])

    async def test_text_mode_reports_usage_warning_only_on_stderr(self):
        service = OfflineService(usage_error=OSError(KEY))
        service_patch, stdout, stderr = self.setup_invocation(service)
        with service_patch:
            code = await run_print(self.settings, "check project", stdout=stdout, stderr=stderr)
        self.assertEqual(code, 0)
        self.assertEqual(stdout.getvalue(), "result [密钥已隐藏]\n")
        self.assertTrue(stderr.getvalue().strip())
        self.assertNotIn(KEY, stderr.getvalue())

    def test_real_cli_does_not_replace_receipt_with_a_startup_error(self):
        for mode in ("json", "stream-json"):
            with self.subTest(mode=mode):
                service = OfflineService(usage_error=OSError(KEY), delivery=DELIVERY)
                service_patch, stdout, stderr = self.setup_invocation(service)
                with service_patch, patch("main.load_settings", return_value=self.settings), \
                        redirect_stdout(stdout), redirect_stderr(stderr):
                    code = cli_main(["--project", str(self.settings.project_root), "-p", "check project",
                                     "--output-format", mode])
                body = self.read_receipt(stdout.getvalue(), mode)
                self.assertEqual((code, body["status"]), (0, "success"))
                self.assertEqual(body["session_id"], service.thread_id)
                self.assertEqual(body["usage"], OBSERVED)
                self.assertEqual(body["delivery"], DELIVERY)
                self.assertTrue(body["usage_warning"])
                self.assertEqual(stderr.getvalue(), "")
