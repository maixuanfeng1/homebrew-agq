from __future__ import annotations

import errno
import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import threading
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Mapping, Protocol, TypeVar

from .i18n import t
from .quota import (
    Credits,
    TerminalScreen,
    Usage,
    _label,
    clean_terminal,
    credits_from_json,
    credits_from_panel,
    usage_from_json,
    usage_from_panel,
)


class QueryError(Exception):
    """The Antigravity CLI did not return usable account data."""


class QueryCancelled(QueryError):
    """The query was cancelled due to a termination signal or user interrupt."""


_MAX_PRINT_OUTPUT_BYTES = 2 * 1024 * 1024
_CREDITS_TIMEOUT = 5.0

if TYPE_CHECKING:
    from ._windows import ProcessJob


class Cancellation(Protocol):
    def is_set(self) -> bool: ...

    def wait(self, timeout: float) -> bool: ...


class _ManagedProcess:
    def __init__(self, process: subprocess.Popen, job: ProcessJob | None) -> None:
        self.process = process
        self.job = job
        self.lock = threading.Lock()
        self.reaped = False


_ACTIVE_PROCS_LOCK = threading.Lock()
_ACTIVE_PROCS: set[_ManagedProcess] = set()


def _is_cancelled(cancel_event: Cancellation | None) -> bool:
    return cancel_event is not None and cancel_event.is_set()


def _sleep_cancelable(seconds: float, cancel_event: Cancellation | None, *, lang: str = "en") -> None:
    if cancel_event is None:
        time.sleep(seconds)
        return
    if cancel_event.wait(seconds):
        raise QueryCancelled(t("err_cancelled", lang))


@contextmanager
def _owned_process(cmd, *, lang: str, cancel_event: Cancellation | None, **kwargs):
    if _is_cancelled(cancel_event):
        raise QueryCancelled(t("err_cancelled", lang))
    job = None
    process = None
    managed = None
    try:
        try:
            if os.name == "nt":
                from ._windows import CREATE_SUSPENDED, ProcessJob

                job = ProcessJob()
                kwargs["creationflags"] = CREATE_SUSPENDED | subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                kwargs["start_new_session"] = True
            process = subprocess.Popen(cmd, **kwargs)
            managed = _ManagedProcess(process, job)
            if job is not None:
                if _is_cancelled(cancel_event):
                    raise QueryCancelled(t("err_cancelled", lang))
                job.start(process.pid)
        except OSError:
            raise QueryError(t("err_start", lang)) from None
        with _ACTIVE_PROCS_LOCK:
            _ACTIVE_PROCS.add(managed)
        if _is_cancelled(cancel_event):
            raise QueryCancelled(t("err_cancelled", lang))
        yield managed
    finally:
        try:
            if managed is not None:
                _terminate_and_reap(managed)
        finally:
            if job is not None:
                job.close()
            if process is not None:
                for stream in (process.stdout, process.stderr):
                    if stream is not None:
                        stream.close()


def _unregister_process(managed: _ManagedProcess) -> None:
    with _ACTIVE_PROCS_LOCK:
        _ACTIVE_PROCS.discard(managed)


def _signal_managed_nonblocking(managed: _ManagedProcess) -> None:
    """Send an immediate termination signal without reaping (reaping stays with the owner thread)."""
    with managed.lock:
        if managed.reaped:
            return
        process = managed.process
        if managed.job is not None:
            managed.job.close()
            return
        pgid = process.pid
        if process.poll() is None or _process_group_alive(pgid):
            with suppress(ProcessLookupError):
                try:
                    os.killpg(pgid, signal.SIGTERM)
                except PermissionError:
                    if process.poll() is None:
                        with suppress(OSError):
                            process.terminate()


def terminate_active_processes(*, grace: float = 0.25) -> None:
    """Signal all active agy subprocess groups to exit promptly; owners reap their own children."""
    with _ACTIVE_PROCS_LOCK:
        snapshot = list(_ACTIVE_PROCS)
    for managed in snapshot:
        _signal_managed_nonblocking(managed)


def _is_absolute_windows_dir(entry: str) -> bool:
    if os.name == "nt":
        return Path(entry).is_absolute()
    return Path(entry).is_absolute() or (len(entry) >= 3 and entry[1] == ":" and entry[2] in ("\\", "/"))


def _find_agy_windows(env: Mapping[str, str], home: Path) -> str | None:
    path_value = env.get("PATH") or env.get("Path") or ""
    for raw_entry in path_value.split(";"):
        entry = raw_entry.strip().strip('"')
        if not entry or not _is_absolute_windows_dir(entry):
            continue
        candidate = Path(entry) / "agy.exe"
        if candidate.is_file():
            return str(candidate)
    local_app_data = (env.get("LOCALAPPDATA") or "").strip().strip('"')
    if local_app_data and _is_absolute_windows_dir(local_app_data):
        fallback = Path(local_app_data) / "agy" / "bin" / "agy.exe"
    else:
        fallback = home / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
    if fallback.is_file():
        return str(fallback)
    return None


def _find_agy_posix(env: Mapping[str, str], home: Path) -> str | None:
    raw_path = env.get("PATH", "")
    absolute_dirs = [entry for entry in raw_path.split(os.pathsep) if entry and os.path.isabs(entry)]
    if absolute_dirs:
        executable = shutil.which("agy", path=os.pathsep.join(absolute_dirs))
        if executable:
            return os.path.abspath(executable)
    fallback = home / ".local/bin/agy"
    if fallback.is_file() and os.access(fallback, os.X_OK):
        return str(fallback)
    return None


def find_agy(lang: str = "en") -> str:
    if os.name == "nt":
        found = _find_agy_windows(os.environ, Path.home())
    else:
        found = _find_agy_posix(os.environ, Path.home())
    if found:
        return found
    raise QueryError(t("err_no_agy", lang))


def agy_environment(
    proxy: str | None,
    direct: bool,
    extra_env: dict[str, str] | None = None,
) -> dict[str, str]:
    env = os.environ.copy()
    if proxy or direct:
        for key in list(env):
            if key.lower() in {"http_proxy", "https_proxy", "all_proxy", "grpc_proxy", "socks_proxy"}:
                del env[key]
    if proxy:
        env.update(HTTP_PROXY=proxy, HTTPS_PROXY=proxy, http_proxy=proxy, https_proxy=proxy)
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    if extra_env:
        env.update(extra_env)
    return env


def query(
    executable: str,
    workspace: Path,
    env: dict[str, str],
    *,
    interactive: bool,
    include_credits: bool,
    lang: str = "en",
    cancel_event: Cancellation | None = None,
) -> tuple[Usage, Credits | None]:
    if _is_cancelled(cancel_event):
        raise QueryCancelled(t("err_cancelled", lang))
    # Only trust the empty directory agq created for this session.
    trusted = list(dict.fromkeys([str(workspace), str(workspace.resolve())]))
    settings = {"trustedWorkspaces": trusted, "disableSlashCommands": False}
    arguments = [executable, "--settings", json.dumps(settings)]
    if interactive:
        return _query_terminal(
            arguments,
            workspace,
            env,
            include_credits,
            lang=lang,
            cancel_event=cancel_event,
        )

    usage_data, usage_text = _print_command(
        arguments,
        workspace,
        env,
        "/usage",
        lang=lang,
        cancel_event=cancel_event,
    )
    usage = usage_from_json(usage_data) or usage_from_panel(usage_text)
    if usage is None:
        raise QueryError(t("err_no_usage_json", lang))
    if not usage.account and isinstance(usage_data.get("account"), str):
        usage.account = _label(usage_data["account"]) or None

    credits = None
    if include_credits and not _is_cancelled(cancel_event):
        try:
            credits_data, credits_text = _print_command(
                arguments,
                workspace,
                env,
                "/credits",
                timeout=_CREDITS_TIMEOUT,
                lang=lang,
                cancel_event=cancel_event,
            )
            credits = credits_from_json(credits_data) or credits_from_panel(credits_text)
        except QueryCancelled:
            raise
        except (QueryError, OSError, ValueError, RecursionError):
            credits = None
    if _is_cancelled(cancel_event):
        raise QueryCancelled(t("err_cancelled", lang))
    return usage, credits


def _print_error(command: str, diagnostics: str, error_code: str | None = None, *, lang: str = "en") -> QueryError:
    combined = f"{error_code or ''} {diagnostics}".lower()
    if any(
        word in combined
        for word in (
            "timed out",
            "timeout",
            "tls",
            "ssl",
            "certificate",
            "connection refused",
            "connection reset",
            "connection error",
            "econnrefused",
            "enetunreach",
            "ehostunreach",
            "enotfound",
            "dns",
            "network",
        )
    ):
        key = "err_network"
    elif any(word in combined for word in ("eligibility", "not eligible", "not currently available")):
        key = "err_eligibility"
    elif any(
        word in combined
        for word in ("login", "sign in", "authenticate", "unauthenticated", "unauthorized", "oauth")
    ):
        key = "err_auth"
    else:
        key = "err_failed"
    return QueryError(t(key, lang, command=command))


def _process_group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _terminate_process_group(process: subprocess.Popen, *, grace: float = 0.35) -> None:
    pgid = process.pid
    # Only signal the process group while the child is still running or descendants remain.
    if process.poll() is None or _process_group_alive(pgid):
        with suppress(ProcessLookupError):
            try:
                os.killpg(pgid, signal.SIGTERM)
            except PermissionError:
                if process.poll() is None:
                    with suppress(OSError):
                        process.terminate()

        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            if process.poll() is not None and not _process_group_alive(pgid):
                return
            time.sleep(0.02)

        if process.poll() is None or _process_group_alive(pgid):
            with suppress(ProcessLookupError):
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except PermissionError:
                    if process.poll() is None:
                        with suppress(OSError):
                            process.kill()
    if process.poll() is None:
        with suppress(subprocess.TimeoutExpired, OSError):
            process.wait(timeout=1.0)


def _terminate_and_reap(managed: _ManagedProcess, *, grace: float = 0.35) -> None:
    """Single-owner termination & reaping: unregisters first, then terminates under lock."""
    _unregister_process(managed)
    with managed.lock:
        if managed.reaped:
            return
        try:
            if managed.job is None:
                _terminate_process_group(managed.process, grace=grace)
            else:
                managed.job.close()
                # Also covers an unassigned, suspended child if Job setup failed.
                if managed.process.poll() is None:
                    with suppress(OSError):
                        managed.process.kill()
                managed.process.wait()
        finally:
            managed.reaped = True


def _run_print_subprocess(
    cmd: list[str],
    workspace: Path,
    env: dict[str, str],
    command: str,
    *,
    timeout: float = 20.0,
    max_bytes: int = _MAX_PRINT_OUTPUT_BYTES,
    lang: str = "en",
    cancel_event: Cancellation | None = None,
) -> tuple[int, str, str]:
    if _is_cancelled(cancel_event):
        raise QueryCancelled(t("err_cancelled", lang))

    popen_kwargs: dict = {
        "cwd": workspace,
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "bufsize": 0,
    }

    stdout_buf = bytearray()
    stderr_buf = bytearray()
    overflow = threading.Event()

    def _drain(stream, target: bytearray) -> None:
        try:
            while True:
                chunk = stream.read(16384)
                if not chunk:
                    break
                if len(target) + len(chunk) > max_bytes:
                    remaining = max(0, max_bytes - len(target))
                    if remaining:
                        target.extend(chunk[:remaining])
                    overflow.set()
                    break
                target.extend(chunk)
        except OSError:
            pass
        finally:
            with suppress(OSError):
                stream.close()

    timed_out = False
    with _owned_process(cmd, lang=lang, cancel_event=cancel_event, **popen_kwargs) as managed:
        process = managed.process
        assert process.stdout is not None and process.stderr is not None
        readers = [
            threading.Thread(target=_drain, args=(process.stdout, stdout_buf), daemon=True),
            threading.Thread(target=_drain, args=(process.stderr, stderr_buf), daemon=True),
        ]
        try:
            for reader in readers:
                reader.start()
            deadline = time.monotonic() + timeout
            while not overflow.is_set() and process.poll() is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                _sleep_cancelable(min(0.02, remaining), cancel_event, lang=lang)
        finally:
            _terminate_and_reap(managed)
            for reader in readers:
                if reader.ident is not None:
                    reader.join(timeout=None if managed.job is not None else 1.0)

    if _is_cancelled(cancel_event):
        raise QueryCancelled(t("err_cancelled", lang))
    if timed_out:
        raise QueryError(t("err_timeout", lang, command=command, seconds=int(timeout)))
    if overflow.is_set():
        raise QueryError(t("err_overflow", lang, command=command))
    return (
        process.returncode if process.returncode is not None else 1,
        stdout_buf.decode("utf-8", errors="replace"),
        stderr_buf.decode("utf-8", errors="replace"),
    )


def _bounded_json_int(value: str) -> int | None:
    # Larger integers cannot represent a finite quota or credit amount.
    return int(value) if len(value.lstrip("-")) <= 309 else None


def _extract_json_envelope(stdout: str, command: str, *, lang: str = "en") -> dict:
    decoder = json.JSONDecoder(parse_int=_bounded_json_int)
    try:
        envelope = decoder.decode(stdout)
    except RecursionError:
        raise QueryError(t("err_not_json", lang, command=command)) from None
    except ValueError:
        candidates: list[dict] = []
        offset = 0
        for line in stdout.splitlines(keepends=True):
            stripped = line.lstrip()
            if stripped.startswith("{"):
                start = offset + (len(line) - len(stripped))
                try:
                    parsed, end = decoder.raw_decode(stdout, start)
                except (ValueError, RecursionError):
                    pass
                else:
                    if isinstance(parsed, dict) and not stdout[end:].strip():
                        candidates.append(parsed)
            offset += len(line)
        if len(candidates) != 1:
            raise QueryError(t("err_not_json", lang, command=command)) from None
        envelope = candidates[0]
    if not isinstance(envelope, dict):
        raise QueryError(t("err_not_json", lang, command=command))
    return envelope


def _print_command(
    arguments: list[str],
    workspace: Path,
    env: dict[str, str],
    command: str,
    *,
    timeout: float = 20.0,
    lang: str = "en",
    cancel_event: Cancellation | None = None,
) -> tuple[dict, str]:
    returncode, stdout, stderr = _run_print_subprocess(
        [*arguments, "-p", command, "--output-format", "json"],
        workspace,
        env,
        command,
        timeout=timeout,
        lang=lang,
        cancel_event=cancel_event,
    )
    if returncode:
        raise _print_error(command, stderr + "\n" + stdout, lang=lang)
    envelope = _extract_json_envelope(stdout, command, lang=lang)
    if envelope.get("status") not in ("SUCCESS", "OK"):
        error_field = envelope.get("error", "")
        error_code = envelope.get("error_code") or envelope.get("error_type")
        if isinstance(error_field, dict):
            error_code = error_code or error_field.get("code") or error_field.get("type")
            error_text = str(error_field.get("message") or error_field)
        else:
            error_text = str(error_field)
        diagnostics = error_text if (error_text or error_code) else stderr
        raise _print_error(command, diagnostics, error_code=str(error_code or ""), lang=lang)

    metadata = envelope.get("command")
    turns = envelope.get("num_turns")
    zero_turns = type(turns) is int and turns == 0
    if metadata is None:
        identifies_command = zero_turns
    else:
        identifies_command = isinstance(metadata, dict) and metadata.get("name") == command
    if not identifies_command or ("num_turns" in envelope and not zero_turns):
        raise QueryError(t("err_not_builtin", lang, command=command))

    raw_data = metadata.get("data") if isinstance(metadata, dict) else None
    data = raw_data if isinstance(raw_data, dict) else {}
    if command == "/usage" and not data.get("account") and envelope.get("account"):
        data = {**data, "account": envelope["account"]}
    response = envelope.get("response")
    return data, clean_terminal(response) if isinstance(response, str) else ""


@contextmanager
def _pty_session(
    arguments: list[str],
    workspace: Path,
    env: dict[str, str],
    *,
    lang: str = "en",
    cancel_event: Cancellation | None = None,
):
    import fcntl
    import pty
    import struct
    import termios

    if _is_cancelled(cancel_event):
        raise QueryCancelled(t("err_cancelled", lang))

    master, slave = pty.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 100, 220, 0, 0))
        with _owned_process(
            arguments,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            cwd=workspace,
            env={**env, "TERM": "xterm-256color", "COLORTERM": "truecolor"},
            lang=lang,
            cancel_event=cancel_event,
        ):
            # The parent must release its PTY slave for EOF to be observable.
            os.close(slave)
            slave = None
            yield master
    finally:
        if slave is not None:
            os.close(slave)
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
_TERMINAL_QUERY_RE = re.compile(
    b"|".join(re.escape(seq) for seq in sorted(_TERMINAL_REPLIES, key=len, reverse=True))
)
_QUERY_PREFIXES = {
    seq[:length]
    for seq in _TERMINAL_REPLIES
    for length in range(1, len(seq))
}
_MAX_QUERY_PREFIX = max(len(prefix) for prefix in _QUERY_PREFIXES)
T = TypeVar("T")


def _reply_terminal_queries(fd: int, pending: bytes) -> bytes:
    last_end = 0
    for match in _TERMINAL_QUERY_RE.finditer(pending):
        with suppress(OSError):
            os.write(fd, _TERMINAL_REPLIES[match.group(0)])
        last_end = match.end()
    remainder = pending[last_end:]
    max_len = min(len(remainder), _MAX_QUERY_PREFIX)
    for length in range(max_len, 0, -1):
        suffix = remainder[-length:]
        if suffix in _QUERY_PREFIXES:
            return suffix
    return b""


def _wait_readable(fd: int, timeout: float) -> bool:
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        return bool(selector.select(timeout))


def _read_pty_with_eof(
    fd: int,
    parse: Callable[[str], T | None],
    timeout: float,
    settle: float = 0,
    *,
    complete_lines_only: bool = False,
    final_parse: Callable[[str], T | None] | None = None,
    cancel_event: Cancellation | None = None,
    lang: str = "en",
) -> tuple[T | None, bool]:
    hard_deadline = time.monotonic() + timeout
    settle_deadline: float | None = None
    screen = TerminalScreen(rows=100, cols=220)
    query_tail = b""
    result: T | None = None
    eof = False
    while True:
        if _is_cancelled(cancel_event):
            raise QueryCancelled(t("err_cancelled", lang))
        active_deadline = settle_deadline if settle_deadline is not None else hard_deadline
        remaining = active_deadline - time.monotonic()
        if remaining <= 0:
            break
        if not _wait_readable(fd, min(0.05, remaining)):
            continue
        try:
            chunk = os.read(fd, 65536)
        except OSError as error:
            if error.errno == errno.EIO:  # The CLI closed the PTY on Linux.
                eof = True
                break
            raise
        if not chunk:
            eof = True
            break
        query_tail = _reply_terminal_queries(fd, query_tail + chunk)
        screen.feed_bytes(chunk)
        parsed = parse(screen.text(complete_lines_only=complete_lines_only))
        if parsed is not None:
            if result is None:
                settle_deadline = min(hard_deadline, time.monotonic() + settle)
            result = parsed
        else:
            result = None
            settle_deadline = None
    if eof:
        screen.finish()
        if final_parse is not None:
            result = final_parse(screen.text(complete_lines_only=False))
        else:
            result = parse(screen.text(complete_lines_only=complete_lines_only))
    return result, eof


def _read_pty(
    fd: int,
    parse: Callable[[str], T | None],
    timeout: float,
    settle: float = 0,
    *,
    complete_lines_only: bool = False,
    final_parse: Callable[[str], T | None] | None = None,
    cancel_event: Cancellation | None = None,
    lang: str = "en",
) -> T | None:
    result, _ = _read_pty_with_eof(
        fd,
        parse,
        timeout,
        settle=settle,
        complete_lines_only=complete_lines_only,
        final_parse=final_parse,
        cancel_event=cancel_event,
        lang=lang,
    )
    return result


def _at_prompt(text: str) -> bool | None:
    if "Antigravity CLI" in text and ("? for shortcuts" in text or "shift+tab" in text):
        return True
    return None


def _send_slash_command(
    fd: int,
    command: bytes,
    cancel_event: Cancellation | None = None,
    *,
    lang: str = "en",
) -> None:
    if _is_cancelled(cancel_event):
        raise QueryCancelled(t("err_cancelled", lang))
    # Give the TUI time to process the command text before submitting it.
    os.write(fd, command)
    _sleep_cancelable(0.12, cancel_event, lang=lang)
    os.write(fd, b"\r")


def _query_terminal(
    arguments: list[str],
    workspace: Path,
    env: dict[str, str],
    include_credits: bool,
    *,
    lang: str = "en",
    cancel_event: Cancellation | None = None,
) -> tuple[Usage, Credits | None]:
    try:
        with _pty_session(arguments, workspace, env, lang=lang, cancel_event=cancel_event) as fd:
            at_prompt, eof = _read_pty_with_eof(
                fd,
                _at_prompt,
                timeout=15,
                cancel_event=cancel_event,
                lang=lang,
            )
            if not at_prompt:
                if eof:
                    raise QueryError(t("err_pty_early_exit", lang))
                raise QueryError(t("err_no_prompt", lang))
            _sleep_cancelable(0.35, cancel_event, lang=lang)
            _send_slash_command(fd, b"/usage", cancel_event, lang=lang)
            usage = _read_pty(
                fd,
                lambda text: usage_from_panel(text, require_complete=True),
                timeout=15,
                settle=0.35,
                cancel_event=cancel_event,
                lang=lang,
            )
            if usage is None:
                raise QueryError(t("err_no_panel", lang))
            credits = None
            if include_credits and not _is_cancelled(cancel_event):
                try:
                    os.write(fd, b"\x1b")
                    _sleep_cancelable(0.2, cancel_event, lang=lang)
                    _send_slash_command(fd, b"/credits", cancel_event, lang=lang)
                    credits = _read_pty(
                        fd,
                        credits_from_panel,
                        timeout=_CREDITS_TIMEOUT,
                        settle=0.35,
                        complete_lines_only=True,
                        final_parse=credits_from_panel,
                        cancel_event=cancel_event,
                        lang=lang,
                    )
                except OSError:
                    credits = None
            return usage, credits
    except QueryCancelled:
        raise
    except OSError:
        raise QueryError(t("err_pty_closed", lang)) from None
