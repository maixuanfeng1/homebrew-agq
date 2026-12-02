import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from agq.agy import (
    QueryError,
    _find_agy_windows,
    _print_error,
    _pty_session,
    _read_pty,
    _reply_terminal_queries,
    _run_print_subprocess,
    agy_environment,
    query,
)
from agq.cli import _dashboard, main as cli_main
from agq.quota import (
    Credits,
    Group,
    Usage,
    Window,
    clean_terminal,
    credits_from_json,
    credits_from_panel,
    iso_reset_time,
    usage_from_json,
    usage_from_panel,
)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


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
        usage = usage_from_panel(clean_terminal(panel), now, require_complete=True)
        self.assertIsNotNone(usage)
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

    def test_negative_percent_and_transient_error_text_are_ignored(self):
        panel = (
            "Models & Quota\n"
            "GROUP ONE\n"
            "  Models within this group: Model A\n"
            "  Weekly Limit Remaining\n"
            "    -12.5%\n"
            "  Five Hour Limit Remaining\n"
            "    80%\n"
            "    Network temporarily unavailable\n"
            "Within each group, models share quota.\n"
        )
        usage = usage_from_panel(panel, require_complete=True)
        self.assertIsNotNone(usage)
        weekly, short = usage.groups[0].buckets
        self.assertIsNone(weekly.remaining_fraction)
        self.assertEqual(short.remaining_fraction, 0.8)
        self.assertFalse(short.disabled)

    def test_only_complete_quota_fields_supply_percentages(self):
        panel = (
            "Models & Quota\n"
            "Weekly Limit Remaining\n"
            "Loading 80%\n"
            "Refreshes in 1h to 100%\n"
            "Five Hour Limit Remaining: 12,5%\n"
            "Monthly Limit Remaining\n"
            "━━━━░░░ 55%\n"
            "Daily Limit Remaining: -5%\n"
            "Hourly Limit Remaining\n"
            "[    ] 100.00%\n"
        )
        weekly, short, monthly, daily, hourly = usage_from_panel(panel).groups[0].buckets
        self.assertIsNone(weekly.remaining_fraction)
        self.assertEqual(short.remaining_fraction, 0.125)
        self.assertEqual(monthly.remaining_fraction, 0.55)
        self.assertIsNone(daily.remaining_fraction)
        self.assertEqual(hourly.remaining_fraction, 1.0)

    def test_credit_zero_disabled_and_unavailable(self):
        self.assertEqual(credits_from_panel("Remaining AI Credits: 0").remaining_credits, 0)
        self.assertEqual(credits_from_panel("Remaining AI Credits: 1,234.5").remaining_credits, 1234.5)
        self.assertEqual(credits_from_panel("Remaining AI Credits: 500 credits").remaining_credits, 500.0)
        self.assertEqual(credits_from_panel("Remaining AI Credits: Not enabled").note, "Not enabled")
        for invalid in ("1e6", "1,23.5", "12,34", "-50", "123abc"):
            with self.subTest(invalid=invalid):
                self.assertIsNone(credits_from_panel(f"Remaining AI Credits: {invalid}"))
        self.assertIsNone(credits_from_panel("Remaining AI Credits:\n1. Unavailable"))

    def test_credits_json_unavailable_and_dashboard_note(self):
        self.assertIsNone(credits_from_json({"note": "Unavailable"}))
        both = credits_from_json({"remaining_credits": 500, "note": "Bonus"})
        self.assertEqual(both, Credits(500.0, "Bonus"))
        usage = Usage(None, [Group("Models", buckets=[Window("Weekly", "weekly", 0.5)])])
        rendered = _dashboard(usage, both, include_credits=True, interval=None)
        self.assertIn("AI Credits  500 (Bonus)", rendered)

    def test_malformed_and_overflowing_reset_times_do_not_crash(self):
        now = datetime(2026, 1, 25, tzinfo=timezone.utc)
        panel = (
            "Models & Quota\n"
            "Weekly Limit Remaining\n"
            "  50%\n"
            "  Refreshes in 1.5h\n"
            "Five Hour Limit Remaining\n"
            "  25%\n"
            "  Refreshes in 999999999999d\n"
        )
        usage = usage_from_panel(panel, now)
        self.assertIsNotNone(usage)
        weekly, short = usage.groups[0].buckets
        self.assertEqual(weekly.remaining_fraction, 0.5)
        self.assertIsNone(weekly.reset_time)
        self.assertEqual(short.remaining_fraction, 0.25)
        self.assertIsNone(short.reset_time)
        too_long = "9" * 5000
        panel = f"Models & Quota\nWeekly Limit Remaining: 50%\nRefreshes in {too_long}d\n"
        self.assertIsNone(usage_from_panel(panel).groups[0].buckets[0].reset_time)
        self.assertEqual(clean_terminal(f"\x1b[{too_long}Cok"), "ok")

        self.assertIsNone(iso_reset_time("0001-01-01T00:00:00+01:00"))
        json_usage = usage_from_json({
            "groups": [{
                "name": "Example",
                "buckets": [{
                    "window": "weekly",
                    "remaining_fraction": 0.4,
                    "reset_time": "0001-01-01T00:00:00+01:00",
                }],
            }]
        })
        self.assertIsNotNone(json_usage)
        self.assertEqual(json_usage.groups[0].buckets[0].remaining_fraction, 0.4)
        self.assertIsNone(json_usage.groups[0].buckets[0].reset_time)

    def test_fractional_reset_timestamps_with_timezone(self):
        for suffix, microseconds in [(".5Z", 500000), (".123456789+00:00", 123456)]:
            with self.subTest(suffix=suffix):
                value = iso_reset_time(f"2026-12-01T04:00:00{suffix}")
                self.assertEqual(value, datetime(2026, 12, 1, 4, microsecond=microseconds, tzinfo=timezone.utc))

    def test_unknown_window_and_status_bar_do_not_corrupt_previous_bucket(self):
        now = datetime(2026, 1, 25, tzinfo=timezone.utc)
        panel = (
            "Models & Quota\n"
            "Weekly Limit Remaining\n"
            "  50%\n"
            "  Refreshes in 2h\n"
            "Monthly Limit Remaining\n"
            "  10%\n"
            "  Refreshes in 20d\n"
            "? for shortcuts   ctx 7%\n"
        )
        usage = usage_from_panel(panel, now)
        self.assertIsNotNone(usage)
        self.assertEqual(len(usage.groups[0].buckets), 2)
        weekly, monthly = usage.groups[0].buckets
        self.assertEqual(weekly.window, "weekly")
        self.assertEqual(weekly.remaining_fraction, 0.5)
        self.assertEqual(weekly.reset_time, "2026-01-25T02:00:00Z")
        self.assertEqual(monthly.window, "monthly")
        self.assertEqual(monthly.remaining_fraction, 0.1)
        self.assertEqual(monthly.reset_time, "2026-02-14T00:00:00Z")

    def test_compact_durations_and_dcs_apc_sequences(self):
        now = datetime(2026, 1, 25, tzinfo=timezone.utc)
        raw = (
            "\x1bPignored-dcs\x1b\\\x1b_Gignored-apc\x1b\\"
            "Models & Quota\n"
            "Weekly Limit Remaining\n"
            "  40%\n"
            "  Refreshes in 1h30m\n"
            "Five Hour Limit Remaining\n"
            "  60%\n"
            "  Refreshes in 1d3h\n"
        )
        usage = usage_from_panel(clean_terminal(raw), now)
        self.assertIsNotNone(usage)
        weekly, short = usage.groups[0].buckets
        self.assertEqual(weekly.reset_time, "2026-01-25T01:30:00Z")
        self.assertEqual(short.reset_time, "2026-01-26T03:00:00Z")

    @patch("agq.agy._wait_readable", return_value=True)
    @patch("agq.agy.os.read", side_effect=[b"Remaining AI Credits: 1,2", b"34\r\n"])
    def test_terminal_waits_for_complete_credit_field(self, read, _wait):
        credits = _read_pty(
            3, credits_from_panel, timeout=1, complete_lines_only=True, final_parse=credits_from_panel
        )
        self.assertEqual(credits.remaining_credits, 1234)
        self.assertEqual(read.call_count, 2)

    @patch("agq.agy._wait_readable", return_value=True)
    @patch("agq.agy.os.read", side_effect=[b"Remaining AI Credits: 1234\r", b"Remaining AI Credits: 5678\r\n"])
    def test_terminal_bare_cr_does_not_confirm_credit_early(self, read, _wait):
        credits = _read_pty(
            3, credits_from_panel, timeout=1, complete_lines_only=True, final_parse=credits_from_panel
        )
        self.assertEqual(credits.remaining_credits, 5678)
        self.assertEqual(read.call_count, 2)

    @patch("agq.agy._wait_readable", return_value=True)
    @patch("agq.agy.os.read", side_effect=[b"Remaining AI Credits: 1234", b""])
    def test_terminal_eof_accepts_credit_without_trailing_newline(self, _read, _wait):
        credits = _read_pty(
            3, credits_from_panel, timeout=1, complete_lines_only=True, final_parse=credits_from_panel
        )
        self.assertEqual(credits.remaining_credits, 1234)

    @patch("agq.agy._wait_readable", return_value=True)
    @patch(
        "agq.agy.os.read",
        side_effect=[
            b"Models & Quota\r\nFIRST\r\n  Models within this group: A\r\n  Weekly Limit Remaining\r\n  7%\r\nWithin each group, models share quota.\r\n",
            b"\x1b[2J\x1b[HModels & Quota\r\nLoading quota summary...\r\n",
            b"",
        ],
    )
    def test_redraw_invalidating_panel_clears_stale_result(self, _read, _wait):
        usage = _read_pty(
            3, lambda text: usage_from_panel(text, require_complete=True), timeout=1, settle=0.5
        )
        self.assertIsNone(usage)

    def test_terminal_queries_replied_in_order_including_duplicates_and_split(self):
        written = []
        with patch("agq.agy.os.write", side_effect=lambda _fd, data: written.append(data)):
            tail = _reply_terminal_queries(3, b"abc\x1b[6nmid\x1b[6n\x1b[c\x1b[")
            self.assertEqual(tail, b"\x1b[")
            tail = _reply_terminal_queries(3, tail + b"6nend")
            self.assertEqual(tail, b"")
        self.assertEqual(written, [b"\x1b[1;1R", b"\x1b[1;1R", b"\x1b[?62;22c", b"\x1b[1;1R"])


class WindowsExecutableLookupTest(unittest.TestCase):
    def test_windows_lookup_ignores_cwd_and_scripts_in_favor_of_absolute_path(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            cwd_dir = root_path / "cwd"
            bin_dir = root_path / "official"
            cwd_dir.mkdir()
            bin_dir.mkdir()
            (cwd_dir / "agy.exe").write_text("evil")
            (cwd_dir / "agy.bat").write_text("@echo evil")
            (bin_dir / "agy.bat").write_text("@echo script")
            official = bin_dir / "agy.exe"
            official.write_text("real")

            old_cwd = os.getcwd()
            try:
                os.chdir(cwd_dir)
                env = {"PATH": f".;relative\\bin;{bin_dir}", "LOCALAPPDATA": str(root_path / "local")}
                self.assertEqual(_find_agy_windows(env, root_path), str(official))
            finally:
                os.chdir(old_cwd)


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
    def result(payload, returncode=0, prefix="", stderr=""):
        return returncode, prefix + json.dumps(payload), stderr

    @patch("agq.agy._run_print_subprocess")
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
        args, _kwargs = run.call_args_list[0]
        self.assertEqual(args[0][-4:], ["-p", "/usage", "--output-format", "json"])
        self.assertIs(json.loads(args[0][2])["disableSlashCommands"], False)
        self.assertEqual(args[1], workspace)
        self.assertLess(run.call_args_list[1].kwargs["timeout"], run.call_args_list[0].kwargs["timeout"])

    @patch("agq.agy._run_print_subprocess")
    def test_oversized_numeric_field_does_not_discard_other_quota_fields(self, run):
        usage = {
            "status": "OK", "command": {"name": "/usage", "data": {"groups": [{
                "buckets": [
                    {"window": "5h", "remaining_fraction": "OVERSIZED"},
                    {"window": "weekly", "remaining_fraction": 0.4},
                ],
            }]}},
        }
        run.side_effect = [
            (0, json.dumps(usage).replace('"OVERSIZED"', "9" * 5000), ""),
            (0, "{bad JSON", ""),
        ]
        result, credits = query("agy", Path("/tmp"), {}, interactive=False, include_credits=True)
        short, weekly = result.groups[0].buckets
        self.assertIsNone(short.remaining_fraction)
        self.assertEqual(weekly.remaining_fraction, 0.4)
        self.assertIsNone(credits)

    @patch("agq.agy._run_print_subprocess")
    def test_model_response_is_rejected(self, run):
        for metadata in ({}, {"command": {"name": "/usage"}}):
            with self.subTest(metadata=metadata):
                run.return_value = self.result({
                    "status": "SUCCESS", "num_turns": 1, **metadata,
                    "response": "Models & Quota\nWeekly Limit Remaining\n99%",
                })
                with self.assertRaisesRegex(QueryError, "did not return a built-in command result"):
                    query("agy", Path("/tmp"), {}, interactive=False, include_credits=False)

    @patch("agq.agy._run_print_subprocess")
    def test_unstructured_output_is_rejected(self, run):
        run.return_value = (0, "Models & Quota\nWeekly Limit Remaining\n99%\n", "")
        with self.assertRaisesRegex(QueryError, "did not return a JSON command result"):
            query("agy", Path("/tmp"), {}, interactive=False, include_credits=False)

    @patch("agq.agy._run_print_subprocess")
    def test_diagnostic_prefix_and_outer_account_preserved(self, run):
        run.return_value = self.result(
            {
                "status": "SUCCESS",
                "num_turns": 0,
                "account": "outer@example.invalid",
                "response": "Models & Quota\nWeekly Limit Remaining\n75%",
            },
            prefix="INFO initializing cli\n",
        )
        usage, _ = query("agy", Path("/tmp"), {}, interactive=False, include_credits=False)
        self.assertEqual(usage.account, "outer@example.invalid")
        self.assertEqual(usage.groups[0].buckets[0].remaining_fraction, 0.75)

    @patch("agq.agy._run_print_subprocess")
    def test_deeply_nested_json_raises_query_error(self, run):
        deep = "[" * 1500 + "]" * 1500
        run.return_value = (0, deep, "")
        with self.assertRaisesRegex(QueryError, "did not return a JSON command result"):
            query("agy", Path("/tmp"), {}, interactive=False, include_credits=False)

    @patch("agq.agy._run_print_subprocess")
    def test_eligibility_error_is_returned_without_retry(self, run):
        run.return_value = self.result(
            {"status": "ERROR", "error": "eligibility check failed"}, returncode=1,
        )
        with self.assertRaisesRegex(QueryError, "eligibility check error"):
            query("agy", Path("/tmp"), {}, interactive=False, include_credits=True)
        run.assert_called_once()

    def test_oauth_timeout_is_classified_as_network_error(self):
        error = _print_error("/usage", "Connection to OAuth token endpoint timed out")
        self.assertIn("could not connect", str(error))


@unittest.skipUnless(sys.platform in ("darwin", "linux"), "POSIX PTY and process group tests")
class LivePtyAndProcessGroupTest(unittest.TestCase):
    def _write_script(self, directory: Path, name: str, body: str) -> Path:
        script = directory / name
        script.write_text(f"#!{sys.executable}\n{textwrap.dedent(body)}\n")
        script.chmod(0o700)
        return script

    def test_delayed_second_group_waits_for_complete_panel(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            fake_agy = self._write_script(
                root_path,
                "agy",
                """
                import sys, time
                sys.stdout.write("Antigravity CLI  ? for shortcuts\\r\\n")
                sys.stdout.flush()
                buf = ""
                while "/usage" not in buf:
                    buf += sys.stdin.read(1)
                sys.stdout.write(
                    "Models & Quota\\r\\n"
                    "FIRST GROUP\\r\\n"
                    "  Models within this group: A\\r\\n"
                    "  Weekly Limit Remaining\\r\\n"
                    "    7%\\r\\n"
                )
                sys.stdout.flush()
                time.sleep(0.55)
                sys.stdout.write(
                    "SECOND GROUP\\r\\n"
                    "  Models within this group: B\\r\\n"
                    "  Five Hour Limit Remaining\\r\\n"
                    "    42%\\r\\n"
                    "Within each group, models share quota.\\r\\n"
                )
                sys.stdout.flush()
                time.sleep(5)
                """,
            )
            usage, credits = query(
                str(fake_agy), root_path, os.environ.copy(), interactive=True, include_credits=False
            )
            self.assertIsNone(credits)
            self.assertEqual(len(usage.groups), 2)
            self.assertEqual(usage.groups[0].buckets[0].remaining_fraction, 0.07)
            self.assertEqual(usage.groups[1].buckets[0].remaining_fraction, 0.42)

    def test_incomplete_pty_panel_fails_instead_of_returning_partial(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            fake_agy = self._write_script(
                root_path,
                "agy",
                """
                import sys, time
                sys.stdout.write("Antigravity CLI  ? for shortcuts\\r\\n")
                sys.stdout.flush()
                buf = ""
                while "/usage" not in buf:
                    buf += sys.stdin.read(1)
                sys.stdout.write(
                    "Models & Quota\\r\\n"
                    "FIRST GROUP\\r\\n"
                    "  Models within this group: A\\r\\n"
                    "  Weekly Limit Remaining\\r\\n"
                    "    7%\\r\\n"
                )
                sys.stdout.flush()
                """,
            )
            with self.assertRaisesRegex(QueryError, "Could not read the complete quota panel"):
                query(str(fake_agy), root_path, os.environ.copy(), interactive=True, include_credits=False)

    def test_pty_early_exit_reports_exit_distinct_from_timeout(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            fake_agy = self._write_script(root_path, "agy", "raise SystemExit(1)")
            with self.assertRaisesRegex(QueryError, "exited before reaching its prompt"):
                query(str(fake_agy), root_path, os.environ.copy(), interactive=True, include_credits=False)

    def test_pty_missing_executable_reports_start_failure(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            with self.assertRaisesRegex(QueryError, "Could not start the Antigravity CLI"):
                query(str(root_path / "missing-agy"), root_path, os.environ.copy(), interactive=True, include_credits=False)

    def test_sigterm_to_cli_cleans_up_agy_process_group(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            pid_file = root_path / "agy.pid"
            fake_agy = self._write_script(
                root_path,
                "agy",
                f"""
                import os, time
                with open({str(pid_file)!r}, "w") as handle:
                    handle.write(str(os.getpid()))
                time.sleep(30)
                """,
            )
            env = {
                **os.environ,
                "PATH": f"{root_path}{os.pathsep}{os.environ.get('PATH', '')}",
                "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
                "AGQ_NO_T3": "1",
            }
            env.pop("AGQ_CONFIG", None)
            with subprocess.Popen(
                [sys.executable, "-c", "from agq.cli import main; raise SystemExit(main())", "--interactive", "--system"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            ) as proc:
                deadline = time.monotonic() + 5
                while not pid_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                agy_pid = int(pid_file.read_text().strip())
                proc.send_signal(signal.SIGTERM)
                returncode = proc.wait(timeout=5)
            self.assertEqual(returncode, 128 + signal.SIGTERM)
            time.sleep(0.1)
            self.assertFalse(_pid_alive(agy_pid))

    def test_sigint_between_spawn_and_registration_still_reaps_child(self):
        spawn = subprocess.Popen
        children = []

        def spawn_and_signal(*args, **kwargs):
            process = spawn([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
            children.append(process)
            os.kill(os.getpid(), signal.SIGINT)
            return process

        with patch("agq.cli.find_agy", return_value="agy"), \
             patch("agq.agy.subprocess.Popen", side_effect=spawn_and_signal):
            self.assertEqual(cli_main(["--system", "--print-mode"]), 130)
        child, = children
        self.assertIsNotNone(child.poll())
        self.assertTrue(child.stdout.closed)
        self.assertTrue(child.stderr.closed)

    def test_pty_session_kills_sigterm_ignoring_descendant_even_after_leader_exits(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            pid_file = root_path / "worker.pid"
            fake_agy = self._write_script(
                root_path,
                "agy",
                f"""
                import subprocess, sys
                worker = subprocess.Popen([
                    sys.executable, "-c",
                    "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"
                ])
                open({str(pid_file)!r}, "w").write(str(worker.pid))
                """,
            )
            with _pty_session([str(fake_agy)], root_path, os.environ.copy()):
                deadline = time.monotonic() + 5
                while not pid_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                time.sleep(0.1)
            worker_pid = int(pid_file.read_text().strip())
            time.sleep(0.1)
            self.assertFalse(_pid_alive(worker_pid))

    def test_print_subprocess_timeout_kills_descendant_group(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            pid_file = root_path / "worker.pid"
            fake_agy = self._write_script(
                root_path,
                "agy",
                f"""
                import subprocess, sys, time
                worker = subprocess.Popen([
                    sys.executable, "-c",
                    "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"
                ])
                with open({str(pid_file)!r}, "w") as handle:
                    handle.write(str(worker.pid))
                time.sleep(30)
                """,
            )
            with self.assertRaisesRegex(QueryError, "timed out"):
                _run_print_subprocess([str(fake_agy)], root_path, os.environ.copy(), "/usage", timeout=0.8)
            worker_pid = int(pid_file.read_text().strip())
            time.sleep(0.1)
            self.assertFalse(_pid_alive(worker_pid))

    def test_print_subprocess_output_limit_aborts_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            fake_agy = self._write_script(
                root_path,
                "agy",
                """
                import sys
                sys.stdout.write("x" * 20000)
                sys.stdout.flush()
                """,
            )
            with self.assertRaisesRegex(QueryError, "returned too much output"):
                _run_print_subprocess(
                    [str(fake_agy)], root_path, os.environ.copy(), "/usage", timeout=5, max_bytes=1024
                )


class CliValidationAndPipeTest(unittest.TestCase):
    def test_invalid_proxy_rejected_without_echoing_credentials(self):
        secret = "super-secret-token"
        for bad in ("", "x", f"http://user:{secret}@bad:99999", "ftp://localhost:8080"):
            with self.subTest(bad=bad):
                err = io.StringIO()
                with redirect_stderr(err):
                    with self.assertRaises(SystemExit) as ctx:
                        cli_main(["--proxy", bad])
                self.assertEqual(ctx.exception.code, 2)
                self.assertNotIn(secret, err.getvalue())

    def test_watch_bounds_rejected(self):
        for bad in ("0", "-10", "99999999999999999999"):
            with self.subTest(bad=bad):
                err = io.StringIO()
                with redirect_stderr(err):
                    with self.assertRaises(SystemExit) as ctx:
                        cli_main(["--watch", bad])
                self.assertEqual(ctx.exception.code, 2)

    @unittest.skipUnless(sys.platform in ("darwin", "linux"), "POSIX pipe behavior test")
    def test_broken_pipe_exits_cleanly_without_120(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            fake_agy = root_path / "agy"
            payload = json.dumps({
                "status": "SUCCESS",
                "num_turns": 0,
                "response": "Models & Quota\nWeekly Limit Remaining\n75%\n",
            })
            fake_agy.write_text(f"#!{sys.executable}\nprint({payload!r})\n")
            fake_agy.chmod(0o700)
            env = {
                **os.environ,
                "PATH": f"{root_path}{os.pathsep}{os.environ.get('PATH', '')}",
                "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
                "AGQ_NO_T3": "1",
            }
            env.pop("AGQ_CONFIG", None)
            with subprocess.Popen(
                [sys.executable, "-c", "from agq.cli import main; raise SystemExit(main())",
                 "--print-mode", "--json", "--no-credits", "--system"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            ) as proc:
                assert proc.stdout is not None and proc.stderr is not None
                proc.stdout.close()
                stderr = proc.stderr.read().decode("utf-8", errors="replace")
                returncode = proc.wait(timeout=10)
            self.assertEqual(returncode, 0, stderr)
            self.assertEqual(stderr, "")


if __name__ == "__main__":
    unittest.main()
