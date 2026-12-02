import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from agq import __version__, updates
from agq.cli import TargetResult, main
from agq.profiles import Profile
from agq.quota import Usage


class UpdateCheckTest(unittest.TestCase):
    def test_latest_release_uses_only_the_official_stable_redirect(self):
        for location, expected in (
            (f"{updates.RELEASE_VERSION_URL}0.10.0", "0.10.0"),
            ("/maixuanfeng1/homebrew-agq/releases/tag/v0.10.0", "0.10.0"),
            (f"{updates.RELEASE_VERSION_URL}0.10.0-rc.1", None),
            ("https://example.invalid/maixuanfeng1/homebrew-agq/releases/tag/v0.10.0", None),
            ("https://github.com/another/repo/releases/tag/v0.10.0", None),
        ):
            with self.subTest(location=location), patch.object(updates, "build_opener") as build:
                opener = build.return_value
                opener.open.side_effect = HTTPError("", 302, "Found", {"Location": location}, io.BytesIO())
                self.assertEqual(updates._fetch_latest_version("http://proxy.invalid:8080", False), expected)
                request = opener.open.call_args.args[0]
                self.assertEqual(request.get_method(), "HEAD")
                self.assertEqual(request.full_url, "https://github.com/maixuanfeng1/homebrew-agq/releases/latest")
                self.assertEqual(build.call_args.args[0].proxies["https"], "http://proxy.invalid:8080")
                opener.open.assert_called_once()

    def test_direct_check_bypasses_proxies_and_handles_timeout(self):
        with patch.object(updates, "build_opener") as build:
            build.return_value.open.side_effect = TimeoutError
            self.assertIsNone(updates._fetch_latest_version(None, True))
        self.assertEqual(build.call_args.args[0].proxies, {})

    def test_successful_and_failed_checks_use_different_cache_lifetimes(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "agq" / "updates.json"
            with patch.object(updates, "_cache_path", return_value=path), \
                 patch.object(updates.time, "time", return_value=1000) as now, \
                 patch.object(updates, "_fetch_latest_version", side_effect=["0.10.0", None, "0.11.0"]) as fetch:
                self.assertEqual(updates._latest_version(None, False), "0.10.0")
                now.return_value += updates._CACHE_TTL - 1
                self.assertEqual(updates._latest_version(None, False), "0.10.0")
                fetch.assert_called_once()

                now.return_value += 1
                self.assertIsNone(updates._latest_version(None, False))
                self.assertIsNone(updates._latest_version(None, False))
                self.assertEqual(fetch.call_count, 2)

                now.return_value += updates._FAILURE_TTL
                self.assertEqual(updates._latest_version(None, False), "0.11.0")
                self.assertEqual(fetch.call_count, 3)

    def test_version_comparison_is_numeric_and_only_notifies_for_a_newer_version(self):
        with patch.object(updates, "_NOTICE_BUDGET", 3):
            for installed, expected in (("0.9.9", "0.10.0"), ("0.10.0", None), ("0.11.0", None)):
                with self.subTest(installed=installed), patch.object(updates, "_latest_version", return_value="0.10.0"):
                    check = updates.UpdateCheck(installed, proxy=None, direct=False)
                    self.assertEqual(check.result(), (True, expected))

    def test_slow_update_check_can_be_left_running(self):
        unblock = threading.Event()

        def fetch(*_):
            unblock.wait(timeout=5)
            return "0.10.0"

        with patch.object(updates, "_latest_version", side_effect=fetch), patch.object(updates, "_NOTICE_BUDGET", 0):
            check = updates.UpdateCheck("0.9.9", proxy=None, direct=False)
            try:
                self.assertEqual(check.result(), (False, None))
            finally:
                unblock.set()
                check._worker.join(timeout=3)
            self.assertEqual(check.result(), (True, "0.10.0"))


class _Terminal(io.StringIO):
    def isatty(self):
        return True


class UpdateNoticeCliTest(unittest.TestCase):
    def _run(self, args, *, terminal=True):
        out = _Terminal() if terminal else io.StringIO()
        err = io.StringIO()
        result = TargetResult(Profile(name=None, source="system"), usage=Usage(None, []))
        with redirect_stdout(out), redirect_stderr(err), \
             patch("agq.cli.find_agy", return_value="agy"), \
             patch("agq.cli._fetch_with_spinner", return_value=[result]):
            code = main(["--system", "--print-mode", "--lang", "zh", *args])
        self.assertEqual(code, 0)
        return out.getvalue(), err.getvalue()

    def test_notice_stays_out_of_the_dashboard_and_appears_once_in_watch_mode(self):
        version = "99.0.0"
        with patch.object(updates, "_latest_version", return_value=version) as fetch, \
             patch.object(updates, "_NOTICE_BUDGET", 3), \
             patch("agq.cli._TerminationState.wait", side_effect=[False, True]), \
             patch.dict(os.environ, {"AGQ_NO_UPDATE_CHECK": "0"}):
            out, err = self._run(["--watch", "--direct"])
        fetch.assert_called_once_with(None, True)
        self.assertIn("Antigravity 实时额度", out)
        self.assertNotIn(version, out)
        self.assertEqual(err.count(f"发现 agq 新版 v{version}，当前为 v{__version__}"), 1)
        self.assertIn(f"{updates.RELEASE_VERSION_URL}{version}", err)
        self.assertIn("brew update && brew upgrade maixuanfeng1/agq/agq", err)

    def test_json_redirected_output_and_opt_out_do_not_start_the_check(self):
        for args, terminal, disabled in ((["--json"], True, "0"), ([], False, "0"), ([], True, "1")):
            with self.subTest(args=args, terminal=terminal, disabled=disabled), \
                 patch("agq.cli.UpdateCheck") as check, \
                 patch.dict(os.environ, {"AGQ_NO_UPDATE_CHECK": disabled}):
                out, err = self._run(args, terminal=terminal)
                check.assert_not_called()
                self.assertEqual(err, "")
                if "--json" in args:
                    self.assertIn("usage", json.loads(out))
