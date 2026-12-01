from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__
from .agy import QueryError, agy_environment, find_agy, query
from .quota import Credits, Usage, Window, iso_reset_time


WINDOW_LABELS = {"5h": "5-hour limit", "weekly": "Weekly limit"}
WINDOW_ORDER = {"5h": 0, "weekly": 1}
_MAX_WATCH_SECONDS = 86400


def _validate_proxy(value: str) -> str | None:
    if not value or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        return None
    try:
        parsed = urlsplit(value)
        _ = parsed.port
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return None
    return value


def _reset_label(reset_time: str | None, now: datetime) -> str:
    reset = iso_reset_time(reset_time)
    if reset is None:
        return ""
    try:
        seconds = int((reset - now).total_seconds())
        clock = reset.astimezone().strftime("%m-%d %H:%M")
    except OverflowError:
        return ""
    if seconds <= 0:
        return f"Resets soon ({clock})"
    days, remainder = divmod(seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes = remainder // 60
    duration = " ".join(f"{count}{unit}" for count, unit in ((days, "d"), (hours, "h"), (minutes, "m")) if count)
    return f"Resets in {duration or '<1m'} ({clock})"


def _bar(window: Window, color: bool) -> str:
    if window.disabled:
        return f"{'-' * 20}  paused"
    if window.remaining_fraction is None:
        return f"{'-' * 20}  unknown"
    fraction = window.remaining_fraction
    filled = round(fraction * 20)
    full, empty = ("#", "-") if os.name == "nt" else ("█", "░")
    bar = full * filled + empty * (20 - filled)
    if color:
        tone = 32 if fraction >= 0.5 else 33 if fraction >= 0.2 else 31
        bar = f"\033[{tone}m{bar}\033[0m"
    return f"{bar}  {fraction:6.1%}"


def _dashboard(usage: Usage, credits: Credits | None, include_credits: bool, interval: int | None) -> str:
    now = datetime.now(timezone.utc)
    timestamp = now.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    lines = [f"Antigravity quotas  |  {timestamp}"]
    if usage.account:
        lines.append(f"Account  {usage.account}")
    color = os.name != "nt" and sys.stdout.isatty() and "NO_COLOR" not in os.environ
    for group in usage.groups:
        lines.extend(("", group.name))
        if group.description:
            lines.append(f"  {group.description}")
        for window in sorted(group.buckets, key=lambda bucket: WINDOW_ORDER.get(bucket.window, 2)):
            label = WINDOW_LABELS.get(window.window, window.name)
            reset = "" if window.disabled else _reset_label(window.reset_time, now)
            lines.append(f"  {label:15}  {_bar(window, color)}  {reset}".rstrip())
    if include_credits:
        balance = "Unavailable"
        if credits is not None:
            if credits.remaining_credits is not None:
                amount = f"{credits.remaining_credits:,}".removesuffix(".0")
                balance = f"{amount} ({credits.note})" if credits.note else amount
            elif credits.note:
                balance = credits.note
        lines.extend(("", f"AI Credits  {balance}"))
    if interval is not None:
        lines.append(f"\nRefresh every {interval}s   Ctrl+C to quit")
    return "\n".join(lines)


class _TerminationSignal(BaseException):
    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


@contextmanager
def _handle_termination_signals():
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    handled: list[tuple[int, object]] = []

    def _raise_termination(signum: int, _frame: object) -> None:
        raise _TerminationSignal(signum)

    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            previous = signal.getsignal(sig)
            signal.signal(sig, _raise_termination)
            handled.append((sig, previous))
        except (OSError, ValueError):
            pass
    try:
        yield
    finally:
        for sig, previous in handled:
            try:
                signal.signal(sig, previous)
            except (OSError, ValueError):
                pass


def _silence_broken_stdout() -> None:
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, sys.stdout.fileno())
        finally:
            os.close(devnull)
    except (AttributeError, OSError, ValueError):
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agq", description="Show Google Antigravity quotas and reset times.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("-w", "--watch", nargs="?", const=300, type=int, metavar="SECONDS",
                        help="refresh continuously (default 300s, minimum 60s, maximum 86400s)")
    parser.add_argument("--json", action="store_true", help="output JSON (one object per line with --watch)")
    parser.add_argument("--no-credits", action="store_true", help="skip the /credits query")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("-i", "--interactive", action="store_true", help="read the agy terminal panel (macOS and Linux)")
    modes.add_argument("-p", "--print-mode", action="store_true", help="use agy print mode")
    network = parser.add_mutually_exclusive_group()
    network.add_argument("--proxy", metavar="URL",
                         help="pass an HTTP(S) proxy to agy (existing NO_PROXY still applies)")
    network.add_argument("--direct", action="store_true", help="clear proxy environment variables for agy")
    args = parser.parse_args(argv)

    has_pty = sys.platform in ("darwin", "linux")
    if args.interactive and not has_pty:
        parser.error("--interactive requires macOS or Linux. Use --print-mode on this platform.")
    if args.proxy is not None and _validate_proxy(args.proxy) is None:
        parser.error("--proxy must be a valid http:// or https:// URL with a hostname.")
    if args.watch is not None and (args.watch <= 0 or args.watch > _MAX_WATCH_SECONDS):
        parser.error(f"--watch must be between 1 and {_MAX_WATCH_SECONDS} seconds.")
    interactive = has_pty and not args.print_mode
    interval = None if args.watch is None else max(60, args.watch)
    include_credits = not args.no_credits

    try:
        with _handle_termination_signals():
            executable = find_agy()
            env = agy_environment(args.proxy, args.direct)
            with tempfile.TemporaryDirectory(prefix="agq-") as temporary:
                workspace = Path(temporary).resolve()
                while True:
                    try:
                        usage, credits = query(executable, workspace, env, interactive=interactive, include_credits=include_credits)
                    except QueryError as error:
                        print(f"agq: {error}", file=sys.stderr)
                        if interval is None:
                            return 1
                    else:
                        if args.json:
                            payload = {"usage": asdict(usage), "credits": asdict(credits) if credits else None}
                            print(json.dumps(payload, indent=2 if interval is None else None), flush=True)
                        else:
                            if interval is not None and sys.stdout.isatty() and os.name != "nt":
                                sys.stdout.write("\033[2J\033[H")
                            print(_dashboard(usage, credits, include_credits, interval), flush=True)
                        if interval is None:
                            return 0
                    time.sleep(interval)
    except BrokenPipeError:
        _silence_broken_stdout()
        return 0
    except _TerminationSignal as terminated:
        return 128 + terminated.signum
    except (QueryError, OSError) as error:
        print(f"agq: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0 if interval is not None else 130
