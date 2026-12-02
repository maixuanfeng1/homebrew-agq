from __future__ import annotations

import argparse
import concurrent.futures
import errno
import json
import os
import signal
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from urllib.parse import urlsplit

from . import __version__
from .agy import Cancellation, QueryCancelled, QueryError, agy_environment, find_agy, query, terminate_active_processes
from .i18n import detect_language, format_reset_label, t
from .profiles import Profile, resolve_targets, sanitize_label, staged_profile_env
from .quota import Credits, Usage, Window, iso_reset_time
from .updates import RELEASE_VERSION_URL, UpdateCheck

WINDOW_ORDER = {"5h": 0, "weekly": 1}
_MAX_WATCH_SECONDS = 86400

RESET = "\033[0m"
BOLD = "\033[1m"
CYAN = "\033[36m"
BRIGHT_CYAN = "\033[96m"
BRIGHT_GREEN = "\033[92m"
BRIGHT_YELLOW = "\033[93m"
BRIGHT_RED = "\033[91m"
WHITE = "\033[37m"
GRAY = "\033[90m"


@dataclass
class TargetResult:
    profile: Profile
    usage: Usage | None = None
    credits: Credits | None = None
    error: str | None = None
    error_code: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.usage is not None


class _TerminationState:
    def __init__(self) -> None:
        self.signum: int | None = None

    def is_set(self) -> bool:
        return self.signum is not None

    def wait(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while not self.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.05, remaining))
        return True

    def exit_code(self, *, watching: bool) -> int:
        if self.signum is None or self.signum == signal.SIGINT:
            return 0 if watching else 130
        return 128 + self.signum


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


def _use_color() -> bool:
    return os.name != "nt" and sys.stdout.isatty() and "NO_COLOR" not in os.environ


def _paint(text: str, code: str, color: bool) -> str:
    return f"{code}{text}{RESET}" if color else text


def _safe_text(value: str | None) -> str:
    return sanitize_label(value) or ""


def _safe_print(text: str, *, stream=None, flush: bool = False) -> None:
    target = sys.stdout if stream is None else stream
    try:
        print(text, file=target, flush=flush)
    except UnicodeEncodeError:
        encoding = getattr(target, "encoding", None) or "utf-8"
        fallback = text.encode(encoding, errors="replace").decode(encoding, errors="replace")
        print(fallback, file=target, flush=flush)


def _window_label(window: Window, lang: str) -> str:
    if window.window == "5h":
        return t("window_5h", lang)
    if window.window == "weekly":
        return t("window_weekly", lang)
    return _safe_text(window.name)


def _pad_label(label: str, width: int, lang: str) -> str:
    if lang == "zh":
        display_len = sum(2 if ord(ch) > 127 else 1 for ch in label)
        return label + " " * max(0, width - display_len)
    return f"{label:<{width}}"


def _bar(window: Window, color: bool, lang: str = "en") -> str:
    if window.disabled:
        rail = _paint("-" * 20, GRAY, color)
        return f"{rail}  {_paint(t('status_paused', lang), GRAY, color)}"
    if window.remaining_fraction is None:
        rail = _paint("-" * 20, GRAY, color)
        return f"{rail}  {_paint(t('status_unknown', lang), GRAY, color)}"
    fraction = window.remaining_fraction
    filled = round(fraction * 20)
    full, empty = ("#", "-") if os.name == "nt" else ("█", "░")
    if fraction >= 0.5:
        tone = BRIGHT_GREEN
    elif fraction >= 0.2:
        tone = BRIGHT_YELLOW
    else:
        tone = BRIGHT_RED
    bar = _paint(full * filled, tone, color) + _paint(empty * (20 - filled), GRAY, color)
    pct = _paint(f"{fraction:6.1%}", BOLD + tone, color)
    return f"{bar}  {pct}"


def _format_credits_balance(credits: Credits | None, lang: str, color: bool) -> str:
    if credits is None:
        return t("credits_unavailable", lang)
    if credits.remaining_credits is not None:
        amount = f"{credits.remaining_credits:,}".removesuffix(".0")
        note = _safe_text(credits.note) if credits.note else None
        if note and lang == "zh" and note.lower() == "not enabled":
            note = t("credits_not_enabled", lang)
        return f"{amount} ({note})" if note else amount
    if credits.note:
        note = _safe_text(credits.note)
        return t("credits_not_enabled", lang) if (lang == "zh" and note.lower() == "not enabled") else note
    return t("credits_unavailable", lang)


def _render_usage_body(
    usage: Usage,
    credits: Credits | None,
    *,
    include_credits: bool,
    now: datetime,
    color: bool,
    lang: str,
) -> list[str]:
    lines: list[str] = []
    if not usage.groups:
        lines.append(t("no_groups", lang))
    else:
        label_width = 9 if lang == "zh" else 15
        for group in usage.groups:
            lines.append("")
            lines.append(_paint(_safe_text(group.name), BOLD + WHITE, color))
            if group.description:
                lines.append(_paint(f"  {_safe_text(group.description)}", GRAY, color))
            for window in sorted(group.buckets, key=lambda bucket: WINDOW_ORDER.get(bucket.window, 2)):
                label = _pad_label(_window_label(window, lang), label_width, lang)
                if window.disabled:
                    extra = _paint(t("paused_note", lang), GRAY, color) if lang == "zh" else ""
                else:
                    reset_text = format_reset_label(iso_reset_time(window.reset_time), now, lang)
                    tone = CYAN if (window.remaining_fraction or 0) > 0 else BRIGHT_RED
                    extra = _paint(reset_text, tone, color) if reset_text else ""
                row = f"  {label}  {_bar(window, color, lang)}"
                if extra:
                    row = f"{row}  {extra}"
                lines.append(row.rstrip())
    if include_credits:
        balance = _format_credits_balance(credits, lang, color)
        lines.extend(("", f"{t('credits_label', lang)}  {balance}"))
    return lines


def _dashboard(
    usage: Usage,
    credits: Credits | None,
    include_credits: bool,
    interval: int | None,
    *,
    lang: str = "en",
    label: str | None = None,
) -> str:
    now = datetime.now(timezone.utc)
    timestamp = now.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    color = _use_color()
    title = _paint(t("title_single", lang), BOLD + BRIGHT_CYAN, color)
    ts = _paint(timestamp, GRAY, color)
    lines = [f"{title}  |  {ts}"]
    safe_label = _safe_text(label)
    safe_account = _safe_text(usage.account)
    if safe_label or safe_account:
        desc = f"{safe_label} ({safe_account})" if (safe_label and safe_account) else (safe_account or safe_label)
        lines.append(_paint(f"{t('account_label', lang)}  {desc}", GRAY, color))
    lines.extend(
        _render_usage_body(
            usage,
            credits,
            include_credits=include_credits,
            now=now,
            color=color,
            lang=lang,
        )
    )
    if interval is not None:
        lines.append("")
        lines.append(_paint(t("watch_footer", lang, interval=interval), GRAY, color))
    return "\n".join(lines)


def _render_results_dashboard(
    results: list[TargetResult],
    *,
    include_credits: bool,
    interval: int | None,
    lang: str,
) -> str:
    if len(results) == 1 and results[0].ok and results[0].usage is not None:
        return _dashboard(
            results[0].usage,
            results[0].credits,
            include_credits,
            interval,
            lang=lang,
            label=results[0].profile.name,
        )

    now = datetime.now(timezone.utc)
    timestamp = now.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    color = _use_color()
    title = _paint(t("title_multi", lang), BOLD + BRIGHT_CYAN, color)
    ts = _paint(timestamp, GRAY, color)
    heavy = "=" * 64 if os.name == "nt" else "═" * 64
    light = "-" * 64 if os.name == "nt" else "─" * 64
    lines = [f"{title}  |  {ts}"]

    for idx, res in enumerate(results):
        lines.append(_paint(heavy, GRAY, color))
        name = _safe_text(res.profile.name or res.profile.instance_id or res.profile.source)
        account = _safe_text((res.usage.account if res.usage else None) or res.profile.account_hint)
        bullet = "*" if os.name == "nt" else "●"
        if not res.ok:
            head = _paint(f"{bullet} {name}", BOLD + BRIGHT_YELLOW, color)
            if account:
                head = f"{head}  {_paint(account, GRAY, color)}"
            lines.append(head)
            lines.append(_paint(light, GRAY, color))
            lines.append(_paint(f"  {_safe_text(res.error)}", BRIGHT_RED, color))
        else:
            assert res.usage is not None
            head = _paint(f"{bullet} {name}", BOLD + BRIGHT_CYAN, color)
            if account:
                head = f"{head}  {_paint(account, WHITE, color)}"
            lines.append(head)
            lines.append(_paint(light, GRAY, color))
            body = _render_usage_body(
                res.usage,
                res.credits,
                include_credits=include_credits,
                now=now,
                color=color,
                lang=lang,
            )
            if body and body[0] == "":
                body = body[1:]
            lines.extend(body)
        if idx < len(results) - 1:
            lines.append("")

    if interval is not None:
        lines.append("")
        lines.append(_paint(t("watch_footer", lang, interval=interval), GRAY, color))
    return "\n".join(lines)


@contextmanager
def _handle_termination_signals():
    state = _TerminationState()
    if threading.current_thread() is not threading.main_thread():
        yield state
        return
    handled: list[tuple[int, object]] = []

    def _record_termination(signum: int, _frame: object) -> None:
        # Recording the signal must not acquire locks or interrupt process setup.
        if state.signum is None:
            state.signum = signum

    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            previous = signal.getsignal(sig)
            signal.signal(sig, _record_termination)
            handled.append((sig, previous))
        except (OSError, ValueError):
            pass
    try:
        yield state
    finally:
        for sig, previous in handled:
            if previous is None:
                continue
            try:
                signal.signal(sig, previous)
            except (OSError, ValueError, TypeError):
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


def _safe_os_error_message(error: OSError, lang: str) -> str:
    reason = errno.errorcode.get(error.errno, type(error).__name__) if error.errno else type(error).__name__
    return t("err_staging_io", lang, reason=reason)


def _fetch_one(
    executable: str,
    profile: Profile,
    *,
    proxy: str | None,
    direct: bool,
    interactive: bool,
    include_credits: bool,
    lang: str,
    cancel_event: Cancellation | None = None,
) -> TargetResult:
    if cancel_event is not None and cancel_event.is_set():
        raise QueryCancelled(t("err_cancelled", lang))
    if profile.missing_token:
        return TargetResult(
            profile=profile,
            error=t("missing_token", lang),
            error_code="missing_token",
        )
    metadata: dict[str, str | None] = {}
    try:
        with staged_profile_env(
            profile.token_path,
            trusted_root=profile.trusted_root,
            metadata=metadata,
        ) as (extra_env, workspace):
            if metadata.get("account_hint"):
                profile = replace(profile, account_hint=metadata["account_hint"])
            if cancel_event is not None and cancel_event.is_set():
                raise QueryCancelled(t("err_cancelled", lang))
            env = agy_environment(proxy, direct, extra_env=extra_env)
            usage, credits = query(
                executable,
                workspace,
                env,
                interactive=interactive,
                include_credits=include_credits,
                lang=lang,
                cancel_event=cancel_event,
            )
        if usage.account:
            usage.account = sanitize_label(usage.account, max_len=254)
        if not usage.account and profile.account_hint:
            usage.account = sanitize_label(profile.account_hint, max_len=254)
        return TargetResult(profile=profile, usage=usage, credits=credits)
    except QueryCancelled:
        raise
    except QueryError as error:
        return TargetResult(profile=profile, error=str(error), error_code="query_error")
    except OSError as error:
        return TargetResult(
            profile=profile,
            error=_safe_os_error_message(error, lang),
            error_code="staging_io",
        )
    except Exception:
        return TargetResult(
            profile=profile,
            error=t("err_unexpected", lang),
            error_code="unexpected_error",
        )


def _fetch_all(
    executable: str,
    targets: list[Profile],
    *,
    proxy: str | None,
    direct: bool,
    interactive: bool,
    include_credits: bool,
    lang: str,
    cancel_event: Cancellation | None = None,
) -> list[TargetResult]:
    if len(targets) == 1:
        return [
            _fetch_one(
                executable,
                targets[0],
                proxy=proxy,
                direct=direct,
                interactive=interactive,
                include_credits=include_credits,
                lang=lang,
                cancel_event=cancel_event,
            )
        ]

    ordered: list[TargetResult | None] = [None] * len(targets)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(targets)))
    cancelled = False
    try:
        future_to_idx = {
            pool.submit(
                _fetch_one,
                executable,
                target,
                proxy=proxy,
                direct=direct,
                interactive=interactive,
                include_credits=include_credits,
                lang=lang,
                cancel_event=cancel_event,
            ): idx
            for idx, target in enumerate(targets)
        }
        pending = set(future_to_idx.keys())
        while pending:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            done, pending = concurrent.futures.wait(
                pending,
                timeout=0.05,
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            for future in done:
                idx = future_to_idx[future]
                try:
                    ordered[idx] = future.result()
                except QueryCancelled:
                    cancelled = True
                except Exception:
                    ordered[idx] = TargetResult(
                        profile=targets[idx],
                        error=t("err_unexpected", lang),
                        error_code="unexpected_error",
                    )
    except KeyboardInterrupt:
        terminate_active_processes()
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        if cancelled:
            terminate_active_processes()
            pool.shutdown(wait=True, cancel_futures=True)
            raise QueryCancelled(t("err_cancelled", lang))
        pool.shutdown(wait=True)
    return [item for item in ordered if item is not None]


def _fetch_with_spinner(
    executable: str,
    targets: list[Profile],
    *,
    proxy: str | None,
    direct: bool,
    interactive: bool,
    include_credits: bool,
    lang: str,
    show_spinner: bool,
    cancel_event: Cancellation | None = None,
) -> list[TargetResult]:
    if not show_spinner:
        return _fetch_all(
            executable,
            targets,
            proxy=proxy,
            direct=direct,
            interactive=interactive,
            include_credits=include_credits,
            lang=lang,
            cancel_event=cancel_event,
        )

    stop = threading.Event()
    if len(targets) > 1:
        names = " / ".join(_safe_text(p.name or p.instance_id or p.source) for p in targets)
        msg = t("spinner_multi", lang, count=len(targets), names=names)
    else:
        msg = t("spinner_single", lang)

    def spin() -> None:
        frames = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
        i = 0
        while not stop.is_set():
            sys.stderr.write(f"\r{CYAN}{frames[i % len(frames)]}{RESET} {msg}")
            sys.stderr.flush()
            i += 1
            if stop.wait(0.08):
                break
        sys.stderr.write("\r\033[2K")
        sys.stderr.flush()

    worker = threading.Thread(target=spin, daemon=True)
    worker.start()
    try:
        return _fetch_all(
            executable,
            targets,
            proxy=proxy,
            direct=direct,
            interactive=interactive,
            include_credits=include_credits,
            lang=lang,
            cancel_event=cancel_event,
        )
    finally:
        stop.set()
        worker.join(timeout=1.0)


def _to_json_payload(results: list[TargetResult]) -> dict:
    if len(results) == 1:
        res = results[0]
        if res.ok and res.usage is not None:
            return {
                "usage": asdict(res.usage),
                "credits": asdict(res.credits) if res.credits else None,
            }
        payload: dict = {
            "usage": None,
            "credits": None,
            "error": res.error,
        }
        if res.error_code:
            payload["error_code"] = res.error_code
        return payload
    accounts = []
    for res in results:
        entry: dict = {
            "name": res.profile.name,
            "source": res.profile.source,
            "status": "ok" if res.ok else "error",
        }
        if res.ok and res.usage is not None:
            entry["usage"] = asdict(res.usage)
            entry["credits"] = asdict(res.credits) if res.credits else None
        else:
            entry["error"] = res.error
            if res.error_code:
                entry["error_code"] = res.error_code
        accounts.append(entry)
    return {"accounts": accounts}


def _target_identity(profile: Profile) -> tuple[str, str | None, object]:
    return profile.source, profile.instance_id or profile.name, (
        profile.token_path if profile.source == "config" else None
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agq",
        description="Show Google Antigravity quotas and reset times (single or multi-account).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    target_group = parser.add_mutually_exclusive_group()
    target_group.add_argument(
        "-P",
        "--profile",
        metavar="NAME",
        help="query only the named profile or T3 Code instance",
    )
    target_group.add_argument(
        "--system",
        action="store_true",
        help="ignore configured/T3 profiles and query the default agy CLI account",
    )
    parser.add_argument(
        "--lang",
        choices=("auto", "en", "zh"),
        default="auto",
        help="display language (default: auto-detect from system locale)",
    )
    parser.add_argument(
        "-w",
        "--watch",
        nargs="?",
        const=300,
        type=int,
        metavar="SECONDS",
        help="refresh continuously (default 300s, minimum 60s, maximum 86400s)",
    )
    parser.add_argument("--json", action="store_true", help="output JSON (one object per line with --watch)")
    parser.add_argument("--no-credits", action="store_true", help="skip the /credits query")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("-i", "--interactive", action="store_true", help="read the agy terminal panel (macOS and Linux)")
    modes.add_argument("-p", "--print-mode", action="store_true", help="use agy print mode")
    network = parser.add_mutually_exclusive_group()
    network.add_argument(
        "--proxy",
        metavar="URL",
        help="use an HTTP(S) proxy for agy and update checks (NO_PROXY still applies)",
    )
    network.add_argument(
        "--direct",
        action="store_true",
        help="clear agy's proxy environment and bypass proxies for update checks",
    )
    args = parser.parse_args(argv)

    lang = detect_language(args.lang)
    has_pty = sys.platform in ("darwin", "linux")
    if args.profile is not None and not args.profile.strip():
        parser.error(t("profile_empty", lang))
    if args.interactive and not has_pty:
        parser.error(t("err_interactive_platform", lang))
    if args.proxy is not None and _validate_proxy(args.proxy) is None:
        parser.error(t("err_invalid_proxy", lang))
    if args.watch is not None and (args.watch <= 0 or args.watch > _MAX_WATCH_SECONDS):
        parser.error(t("err_watch_bounds", lang, max_seconds=_MAX_WATCH_SECONDS))
    interactive = has_pty and not args.print_mode
    interval = None if args.watch is None else max(60, args.watch)
    include_credits = not args.no_credits
    show_spinner = not args.json and os.name != "nt" and sys.stderr.isatty()

    with _handle_termination_signals() as term_state:
        try:
            executable = find_agy(lang=lang)
            update_check = None
            if not args.json and sys.stdout.isatty() and os.environ.get("AGQ_NO_UPDATE_CHECK") != "1":
                update_check = UpdateCheck(__version__, proxy=args.proxy, direct=args.direct)
            previous_targets: list[Profile] = []
            while True:
                if term_state.is_set():
                    return term_state.exit_code(watching=interval is not None)

                next_refresh = time.monotonic() + interval if interval is not None else None
                try:
                    targets = resolve_targets(
                        profile_filter=args.profile,
                        force_system=args.system,
                        lang=lang,
                    )
                    if previous_targets and list(map(_target_identity, targets)) != list(
                        map(_target_identity, previous_targets)
                    ):
                        raise ValueError(t("watch_targets_changed", lang))
                except (ValueError, OSError) as error:
                    if not previous_targets:
                        raise
                    message = _safe_os_error_message(error, lang) if isinstance(error, OSError) else str(error)
                    results = [
                        TargetResult(profile, error=message, error_code="profile_config")
                        for profile in previous_targets
                    ]
                else:
                    previous_targets = targets
                    results = _fetch_with_spinner(
                        executable,
                        targets,
                        proxy=args.proxy,
                        direct=args.direct,
                        interactive=interactive,
                        include_credits=include_credits,
                        lang=lang,
                        show_spinner=show_spinner,
                        cancel_event=term_state,
                    )

                if term_state.is_set():
                    return term_state.exit_code(watching=interval is not None)

                single_error = len(results) == 1 and not results[0].ok
                if single_error and (not args.json or interval is None):
                    _safe_print(f"agq: {results[0].error}", stream=sys.stderr)
                elif args.json:
                    print(
                        json.dumps(_to_json_payload(results), ensure_ascii=True, indent=2 if interval is None else None),
                        flush=True,
                    )
                else:
                    if interval is not None and sys.stdout.isatty() and os.name != "nt":
                        sys.stdout.write("\033[2J\033[H")
                    _safe_print(
                        _render_results_dashboard(
                            results,
                            include_credits=include_credits,
                            interval=interval,
                            lang=lang,
                        ),
                        flush=True,
                    )

                if update_check is not None:
                    finished, new_version = update_check.result()
                    if term_state.is_set():
                        return term_state.exit_code(watching=interval is not None)
                    if finished:
                        update_check = None
                    if new_version is not None:
                        _safe_print(
                            t(
                                "update_available", lang, current=__version__, latest=new_version,
                                url=f"{RELEASE_VERSION_URL}{new_version}",
                            ),
                            stream=sys.stderr,
                            flush=True,
                        )

                if interval is None:
                    return int(any(not res.ok for res in results))
                assert next_refresh is not None
                if term_state.wait(next_refresh - time.monotonic()):
                    return term_state.exit_code(watching=True)
        except BrokenPipeError:
            _silence_broken_stdout()
            return 0
        except (QueryCancelled, KeyboardInterrupt):
            terminate_active_processes()
            return term_state.exit_code(watching=interval is not None)
        except (QueryError, ValueError, OSError) as error:
            if term_state.is_set():
                return term_state.exit_code(watching=interval is not None)
            msg = _safe_os_error_message(error, lang) if isinstance(error, OSError) else str(error)
            _safe_print(f"agq: {msg}", stream=sys.stderr)
            return 1
