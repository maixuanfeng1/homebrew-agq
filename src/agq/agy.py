from __future__ import annotations

import errno
import json
import os
import select
import shutil
import signal
import subprocess
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Callable, TypeVar

from .quota import (
    Credits,
    Usage,
    clean_terminal,
    credits_from_json,
    credits_from_panel,
    usage_from_json,
    usage_from_panel,
)


class QueryError(Exception):
    """The Antigravity CLI did not return usable account data."""


def find_agy() -> str:
    executable = shutil.which("agy")
    if executable:
        return os.path.abspath(executable)
    if os.name != "nt":
        fallback = Path.home() / ".local/bin/agy"
    else:
        app_data = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
        fallback = app_data / "agy/bin/agy.exe"
    if fallback.is_file() and os.access(fallback, os.X_OK):
        return str(fallback)
    raise QueryError("Could not find agy. Install the official Antigravity CLI and add it to PATH.")


def agy_environment(proxy: str | None, direct: bool) -> dict[str, str]:
    env = os.environ.copy()
    if proxy or direct:
        for key in list(env):
            if key.lower() in {"http_proxy", "https_proxy", "all_proxy", "grpc_proxy", "socks_proxy"}:
                del env[key]
    if proxy:
        env.update(HTTP_PROXY=proxy, HTTPS_PROXY=proxy, http_proxy=proxy, https_proxy=proxy)
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    return env


def query(
    executable: str,
    workspace: Path,
    env: dict[str, str],
    *,
    interactive: bool,
    include_credits: bool,
) -> tuple[Usage, Credits | None]:
    # Only trust the empty directory agq created for this session.
    settings = {"trustedWorkspaces": [str(workspace)], "disableSlashCommands": False}
    arguments = [executable, "--settings", json.dumps(settings)]
    if interactive:
        return _query_terminal(arguments, workspace, env, include_credits)

    usage_data, usage_text = _print_command(arguments, workspace, env, "/usage")
    usage = usage_from_json(usage_data) or usage_from_panel(usage_text)
    if usage is None:
        raise QueryError("Could not read quota data from agy /usage. Check /usage in agy.")

    credits = None
    if include_credits:
        with suppress(QueryError):
            credits_data, credits_text = _print_command(arguments, workspace, env, "/credits")
            credits = credits_from_json(credits_data) or credits_from_panel(credits_text)
    return usage, credits


def _print_error(command: str, diagnostics: str) -> QueryError:
    diagnostics = diagnostics.lower()
    if any(word in diagnostics for word in ("eligibility", "not eligible", "not currently available")):
        detail = "reported an eligibility check error. Check account access in agy."
    elif any(word in diagnostics for word in ("login", "sign in", "authenticate", "oauth")):
        detail = "could not authenticate. Open agy and complete sign-in."
    elif any(word in diagnostics for word in ("timeout", "timed out", "network", "tls", "connection")):
        detail = "could not connect. Check the network and proxy settings."
    else:
        detail = "failed. Open agy to check the command and the installed CLI version."
    return QueryError(f"agy {command} {detail}")


def _print_command(
    arguments: list[str], workspace: Path, env: dict[str, str], command: str
) -> tuple[dict, str]:
    try:
        proc = subprocess.run(
            [*arguments, "-p", command, "--output-format", "json"],
            cwd=workspace, env=env, stdin=subprocess.DEVNULL, capture_output=True,
            encoding="utf-8", errors="replace", timeout=20,
        )
    except subprocess.TimeoutExpired:
        raise QueryError(f"agy {command} timed out after 20 seconds.") from None
    except OSError:
        raise QueryError("Could not start the Antigravity CLI.") from None

    if proc.returncode:
        raise _print_error(command, proc.stderr + proc.stdout)
    try:
        envelope = json.loads(proc.stdout)
    except ValueError:
        raise QueryError(f"agy {command} did not return a JSON command result.") from None
    if not isinstance(envelope, dict):
        raise QueryError(f"agy {command} did not return a JSON command result.")
    if envelope.get("status") not in ("SUCCESS", "OK"):
        raise _print_error(command, proc.stderr + str(envelope.get("error", "")))

    metadata = envelope.get("command")
    turns = envelope.get("num_turns")
    zero_turns = type(turns) is int and turns == 0
    if metadata is None:
        identifies_command = zero_turns
    else:
        identifies_command = isinstance(metadata, dict) and metadata.get("name") == command
    if not identifies_command or ("num_turns" in envelope and not zero_turns):
        raise QueryError(f"agy {command} did not return a built-in command result.")

    raw_data = metadata.get("data") if isinstance(metadata, dict) else None
    data = raw_data if isinstance(raw_data, dict) else {}
    if command == "/usage" and not data.get("account") and envelope.get("account"):
        data = {**data, "account": envelope["account"]}
    response = envelope.get("response")
    return data, clean_terminal(response) if isinstance(response, str) else ""


@contextmanager
def _pty_session(arguments: list[str], workspace: Path, env: dict[str, str]):
    import fcntl
    import pty
    import struct
    import termios

    master, slave = pty.openpty()
    try:
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 100, 220, 0, 0))
            process = subprocess.Popen(
                arguments,
                stdin=slave, stdout=slave, stderr=slave,
                cwd=workspace, env={**env, "TERM": "xterm-256color", "COLORTERM": "truecolor"},
                start_new_session=True,
            )
        finally:
            os.close(slave)
        try:
            yield master
        finally:
            if process.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=0.35)
                except subprocess.TimeoutExpired:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
    finally:
        os.close(master)


_TERMINAL_REPLIES = {
    b"\x1b[>c": b"\x1b[>0;276;0c",
    b"\x1b[>0c": b"\x1b[>0;276;0c",
    b"\x1b[c": b"\x1b[?62;22c",
    b"\x1b[0c": b"\x1b[?62;22c",
    b"\x1b[6n": b"\x1b[1;1R",
    b"\x1b[?u": b"\x1b[?0u",
    b"\x1b]11;?": b"\x1b]11;rgb:1e1e/1e1e/1e1e\x1b\\",
    b"\x1b]10;?": b"\x1b]10;rgb:ffff/ffff/ffff\x1b\\",
}
_QUERY_TAIL = max(map(len, _TERMINAL_REPLIES)) - 1
T = TypeVar("T")


def _read_pty(fd: int, parse: Callable[[str], T | None], timeout: float, settle: float = 0) -> T | None:
    deadline = time.monotonic() + timeout
    transcript = bytearray()
    query_tail = b""
    result = None
    while (remaining := deadline - time.monotonic()) > 0:
        if not select.select([fd], [], [], min(0.1, remaining))[0]:
            continue
        try:
            chunk = os.read(fd, 65536)
        except OSError as error:
            if error.errno == errno.EIO:  # The CLI closed the PTY on Linux.
                break
            raise
        if not chunk:
            break
        pending = query_tail + chunk
        for request, reply in _TERMINAL_REPLIES.items():
            if request in pending:
                os.write(fd, reply)
                pending = pending.replace(request, b"")
        query_tail = pending[-_QUERY_TAIL:]
        transcript.extend(chunk)
        if len(transcript) > 256 * 1024:
            del transcript[:-256 * 1024]
        parsed = parse(clean_terminal(transcript.decode("utf-8", errors="replace")))
        if parsed is not None:
            if result is None:
                deadline = min(deadline, time.monotonic() + settle)
            result = parsed
    return result


def _at_prompt(text: str) -> bool | None:
    if "Antigravity CLI" in text and ("? for shortcuts" in text or "shift+tab" in text):
        return True
    return None


def _send_slash_command(fd: int, command: bytes) -> None:
    # Give the TUI time to process the command text before submitting it.
    os.write(fd, command)
    time.sleep(0.12)
    os.write(fd, b"\r")


def _query_terminal(
    arguments: list[str], workspace: Path, env: dict[str, str], include_credits: bool
) -> tuple[Usage, Credits | None]:
    try:
        with _pty_session(arguments, workspace, env) as fd:
            if not _read_pty(fd, _at_prompt, timeout=15):
                raise QueryError("agy did not reach its prompt. Open agy and finish setup or sign-in.")
            time.sleep(0.35)
            _send_slash_command(fd, b"/usage")
            usage = _read_pty(fd, usage_from_panel, timeout=15, settle=0.35)
            if usage is None:
                raise QueryError("Could not read the quota panel. Check /usage in agy or try --print-mode.")
            credits = None
            if include_credits:
                with suppress(OSError):
                    os.write(fd, b"\x1b")
                    time.sleep(0.2)
                    _send_slash_command(fd, b"/credits")
                    credits = _read_pty(
                        fd, lambda text: credits_from_panel(text, complete_lines_only=True),
                        timeout=5, settle=0.35,
                    )
            return usage, credits
    except OSError:
        raise QueryError("The agy terminal session closed unexpectedly.") from None
