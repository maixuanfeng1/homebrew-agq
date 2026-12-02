from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from agq.agy import QueryCancelled, QueryError, _print_command, _run_print_subprocess
from agq.profiles import discover_t3_profiles, staged_profile_env


@unittest.skipUnless(os.name == "nt", "native Windows tests")
class WindowsTest(unittest.TestCase):
    def test_print_mode_reads_a_privately_staged_token(self):
        from agq._windows import _close, _open_checked, _read_owner_and_dacl

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token = root / "source-token"
            token.write_text('{"id_token_email": "windows@example.invalid"}')
            fake_cli = root / "fake_cli.py"
            fake_cli.write_text(
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "token = Path(os.environ['GEMINI_HOME']) / 'antigravity-cli' / 'antigravity-oauth-token'\n"
                "data = {'account': json.loads(token.read_text())['id_token_email']}\n"
                "name = sys.argv[sys.argv.index('-p') + 1]\n"
                "print(json.dumps({'status': 'OK', 'command': {'name': name, 'data': data}}))\n"
            )
            with staged_profile_env(token) as (staged_env, workspace):
                env = {**os.environ, **staged_env}
                data, _ = _print_command([sys.executable, str(fake_cli)], workspace, env, "/usage")
                self.assertEqual(data["account"], "windows@example.invalid")
                staging = Path(staged_env["HOME"])
                staged_token = Path(env["GEMINI_HOME"]) / "antigravity-cli" / "antigravity-oauth-token"
                with ExitStack() as handles:
                    directory = _open_checked(staging, directory=True, read_acl=True)
                    handles.callback(_close, directory)
                    file = _open_checked(staged_token, directory=False, read_acl=True)
                    handles.callback(_close, file)
                    private_acl = _read_owner_and_dacl(directory)
                    token_acl = _read_owner_and_dacl(file)
                # The directory is owned by the current user. Its token may have a different
                # default owner, but must inherit only the current user's full-access entry.
                user_sid = private_acl.removeprefix("O:").split("D:", 1)[0]
                self.assertEqual(re.findall(r"\(([^()]*)\)", token_acl), [f"A;ID;FA;;;{user_sid}"])
            self.assertFalse(staging.exists())

    def test_acl_failure_prevents_credential_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            token = Path(tmp) / "source-token"
            token.write_text("{}")
            with patch("agq._windows._verify_private_directory", side_effect=OSError("invalid ACL")), \
                 patch("agq.profiles._write_private_file") as write:
                with self.assertRaisesRegex(OSError, "invalid ACL"):
                    with staged_profile_env(token):
                        self.fail("Should fail before staging credentials")
                write.assert_not_called()
            with patch.dict(os.environ, {"LOCALAPPDATA": ""}), \
                 patch("agq.profiles._write_private_file") as write:
                with self.assertRaisesRegex(OSError, "LOCALAPPDATA"):
                    with staged_profile_env(token):
                        self.fail("Should require the user-specific staging base")
                write.assert_not_called()

    def test_t3_instance_junction_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "settings.json").write_text(json.dumps({"providerInstances": {
                "antigravity": {"driver": "antigravity", "enabled": True}
            }}))
            instance = root / "providers" / "antigravity" / hashlib.sha256(b"antigravity").hexdigest()
            instance.parent.mkdir(parents=True)
            other = root / "other-account" / "antigravity-acp"
            other.mkdir(parents=True)
            (other / "antigravity-oauth-token").write_text("{}")
            cmd = Path(os.environ["SystemRoot"]) / "System32/cmd.exe"
            subprocess.run([str(cmd), "/d", "/c", "mklink", "/J", str(instance), str(other.parent)],
                           check=True, capture_output=True, timeout=10)
            try:
                profile, = discover_t3_profiles(root)
                with self.assertRaisesRegex(OSError, "reparse point"):
                    with staged_profile_env(profile.token_path, trusted_root=profile.trusted_root):
                        self.fail("Should not stage a credential through a junction")
            finally:
                instance.rmdir()

    def test_job_reaps_descendant_holding_pipes(self):
        from ctypes import get_last_error, wintypes as w

        from agq._windows import _bind, _close, _kernel

        open_process = _bind(_kernel, "OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
        wait_for_exit = _bind(_kernel, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
        for outcome in ("normal", "timeout", "cancel"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pid_file = root / "child.pid"
                cancel = threading.Event()
                script = (
                    "import subprocess, sys, time\n"
                    "from pathlib import Path\n"
                    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'])\n"
                    f"marker = Path({str(pid_file)!r})\n"
                    "temporary = marker.with_suffix('.tmp')\n"
                    "temporary.write_text(str(child.pid))\n"
                    "temporary.replace(marker)\n"
                    "print('parent output', flush=True)\n"
                    f"time.sleep({0 if outcome == 'normal' else 20})\n"
                )

                def cancel_when_running() -> None:
                    deadline = time.monotonic() + 10
                    while not pid_file.exists() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    cancel.set()

                worker = threading.Thread(target=cancel_when_running) if outcome == "cancel" else None
                if worker is not None:
                    worker.start()
                try:
                    args = ([sys.executable, "-c", script], root, os.environ.copy(), "/usage")
                    if outcome == "normal":
                        code, stdout, _ = _run_print_subprocess(*args, timeout=10)
                        self.assertEqual((code, stdout.splitlines()), (0, ["parent output"]))
                    elif outcome == "timeout":
                        with self.assertRaisesRegex(QueryError, "timed out"):
                            _run_print_subprocess(*args, timeout=3)
                    else:
                        with self.assertRaises(QueryCancelled):
                            _run_print_subprocess(*args, timeout=12, cancel_event=cancel)
                finally:
                    if worker is not None:
                        worker.join()
                pid = int(pid_file.read_text())
                handle = open_process(0x100000, False, pid)  # SYNCHRONIZE
                if handle:  # Windows may have already destroyed the process object.
                    try:
                        self.assertEqual(wait_for_exit(handle, 2000), 0, f"Child {pid} is still running")
                    finally:
                        _close(handle)
                else:
                    self.assertEqual(get_last_error(), 87)  # ERROR_INVALID_PARAMETER, PID was reaped.
