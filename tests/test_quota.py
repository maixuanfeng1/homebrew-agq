import json
import os
import subprocess
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from agq.agy import QueryError, _read_pty, agy_environment, query
from agq.quota import clean_terminal, credits_from_panel, iso_reset_time, usage_from_panel


class QuotaPanelTest(unittest.TestCase):
    def test_groups_ansi_reset_and_paused_window(self):
        panel = (
            "\x1b[H\x1b[1mModels & Quota\x1b[0m\r\n"
            "Account: developer@example.invalid\n"
            "FIRST MODEL GROUP\n"
            "  Models within this group: Example A\n"
            "  Weekly Limit Remaining\n"
            "    [█░] 12.5%\n"
            "    Refreshes in 1d 3h 10m\n"
            "SECOND MODEL GROUP\n"
            "  Models within this group: Example B\n"
            "  Five Hour Limit Remaining\n"
            "    Paused\n"
            "Within each group, models share quota.\n"
        )
        now = datetime(2026, 1, 25, tzinfo=timezone.utc)
        usage = usage_from_panel(clean_terminal(panel), now)
        self.assertEqual(usage.account, "developer@example.invalid")
        weekly, paused = [group.buckets[0] for group in usage.groups]
        self.assertEqual(weekly.remaining_fraction, 0.125)
        self.assertEqual(weekly.reset_time, "2026-01-26T03:10:00Z")
        self.assertTrue(paused.disabled)

    def test_missing_percentage_and_real_zero_are_distinct(self):
        panel = "Models & Quota\nWeekly Limit Remaining\n0.0%\nFive Hour Limit Remaining\n"
        weekly, short = usage_from_panel(panel).groups[0].buckets
        self.assertEqual(weekly.remaining_fraction, 0.0)
        self.assertIsNone(short.remaining_fraction)
        self.assertIsNone(usage_from_panel("Models & Quota\nWeekly Limit Remaining\nLoading quota summary"))

    def test_credit_zero_disabled_and_unavailable(self):
        self.assertEqual(credits_from_panel("Remaining AI Credits: 0").remaining_credits, 0)
        self.assertEqual(credits_from_panel("Remaining AI Credits: 1,234.5").remaining_credits, 1234.5)
        self.assertEqual(credits_from_panel("Remaining AI Credits: Not enabled").note, "Not enabled")
        self.assertIsNone(credits_from_panel("Remaining AI Credits:\n1. Unavailable"))

    @patch("agq.agy.select.select", return_value=([3], [], []))
    @patch("agq.agy.os.read", side_effect=[b"Remaining AI Credits: 1,2", b"34\r\n"])
    def test_terminal_waits_for_complete_credit_field(self, read, _select):
        credits = _read_pty(3, lambda text: credits_from_panel(text, complete_lines_only=True), timeout=1)
        self.assertEqual(credits.remaining_credits, 1234)
        self.assertEqual(read.call_count, 2)

    def test_fractional_reset_timestamps_with_timezone(self):
        for suffix, microseconds in [(".5Z", 500000), (".123456789+00:00", 123456)]:
            with self.subTest(suffix=suffix):
                value = iso_reset_time(f"2026-12-01T04:00:00{suffix}")
                self.assertEqual(value, datetime(2026, 12, 1, 4, microsecond=microseconds, tzinfo=timezone.utc))


class ProxyEnvironmentTest(unittest.TestCase):
    def test_explicit_routing_clears_alternate_proxies(self):
        inherited = {"HTTPS_PROXY": "http://example.invalid:80", "GRPC_PROXY": "http://example.invalid:81",
                     "socks_proxy": "socks5://example.invalid:82", "NO_PROXY": "localhost"}
        with patch.dict(os.environ, inherited, clear=True):
            self.assertEqual(agy_environment(None, False)["GRPC_PROXY"], inherited["GRPC_PROXY"])
            direct = agy_environment(None, True)
            proxy_url = "http://localhost:8080"
            explicit = agy_environment(proxy_url, False)
        for variable in ("GRPC_PROXY", "socks_proxy"):
            self.assertNotIn(variable, direct)
            self.assertNotIn(variable, explicit)
        self.assertNotIn("HTTPS_PROXY", direct)
        self.assertEqual(explicit["HTTPS_PROXY"], proxy_url)
        self.assertEqual(explicit["NO_PROXY"], "localhost")


class PrintModeTest(unittest.TestCase):
    @staticmethod
    def result(payload, returncode=0):
        return subprocess.CompletedProcess([], returncode, stdout=json.dumps(payload), stderr="")

    @patch("agq.agy.subprocess.run")
    def test_structured_quota_survives_optional_credits_failure(self, run):
        run.side_effect = [
            self.result({
                "status": "SUCCESS",
                "command": {"name": "/usage", "data": {"groups": [{
                    "name": "Example Models",
                    "buckets": [{"window": "5h", "remaining_fraction": 0.8}],
                }]}},
            }),
            self.result({"status": "ERROR", "error": "not authenticated"}, returncode=1),
        ]
        workspace = Path("/temporary/agq-test")
        usage, credits = query("agy", workspace, {}, interactive=False, include_credits=True)
        self.assertEqual(usage.groups[0].buckets[0].remaining_fraction, 0.8)
        self.assertIsNone(credits)
        args, kwargs = run.call_args_list[0]
        self.assertEqual(args[0][-4:], ["-p", "/usage", "--output-format", "json"])
        self.assertIs(json.loads(args[0][2])["disableSlashCommands"], False)
        self.assertEqual(kwargs["cwd"], workspace)

    @patch("agq.agy.subprocess.run")
    def test_model_response_is_rejected(self, run):
        for metadata in ({}, {"command": {"name": "/usage"}}):
            with self.subTest(metadata=metadata):
                run.return_value = self.result({
                    "status": "SUCCESS", "num_turns": 1, **metadata,
                    "response": "Models & Quota\nWeekly Limit Remaining\n99%",
                })
                with self.assertRaisesRegex(QueryError, "did not return a built-in command result"):
                    query("agy", Path("/tmp"), {}, interactive=False, include_credits=False)

    @patch("agq.agy.subprocess.run")
    def test_unstructured_output_is_rejected(self, run):
        run.return_value = subprocess.CompletedProcess(
            [], 0, stdout="Models & Quota\nWeekly Limit Remaining\n99%\n", stderr="",
        )
        with self.assertRaisesRegex(QueryError, "did not return a JSON command result"):
            query("agy", Path("/tmp"), {}, interactive=False, include_credits=False)

    @patch("agq.agy.subprocess.run")
    def test_zero_turn_panel_response_is_accepted(self, run):
        run.return_value = self.result({
            "status": "SUCCESS", "num_turns": 0,
            "response": "Models & Quota\nWeekly Limit Remaining\n75%",
        })
        usage, _ = query("agy", Path("/tmp"), {}, interactive=False, include_credits=False)
        self.assertEqual(usage.groups[0].buckets[0].remaining_fraction, 0.75)

    @patch("agq.agy.subprocess.run")
    def test_eligibility_error_is_returned_without_retry(self, run):
        run.return_value = self.result(
            {"status": "ERROR", "error": "eligibility check failed"}, returncode=1,
        )
        with self.assertRaisesRegex(QueryError, "eligibility check error"):
            query("agy", Path("/tmp"), {}, interactive=False, include_credits=True)
        run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
