from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone


@dataclass
class Window:
    name: str
    window: str
    remaining_fraction: float | None = None
    reset_time: str | None = None
    disabled: bool = False


@dataclass
class Group:
    name: str
    description: str = ""
    buckets: list[Window] = field(default_factory=list)


@dataclass
class Usage:
    account: str | None
    groups: list[Group]


@dataclass
class Credits:
    remaining_credits: float | None
    note: str | None = None


_ANSI = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-Z\\-_]")
_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_DESCRIPTION = "Models within this group:"
_WINDOW = re.compile(r"^(Weekly|Five Hour|5[- ]?Hour) Limit\b", re.IGNORECASE)
_PERCENTAGE = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_REFRESH = re.compile(r"Refreshes? in\s+([^\n]+)", re.IGNORECASE)
_DURATION = re.compile(r"(\d+)\s*([dhms])\b", re.IGNORECASE)
_CREDITS = re.compile(r"^[ \t]*Remaining AI Credits:[ \t]*([^\r\n]+)", re.MULTILINE | re.IGNORECASE)


def clean_terminal(text: str) -> str:
    text = _CONTROLS.sub("", _ANSI.sub("", text))
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _label(value: object) -> str:
    return " ".join(clean_terminal(value).split()) if isinstance(value, str) else ""


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if 0 <= number < float("inf") else None


def iso_reset_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    # Python 3.9 and 3.10 accept only three or six fractional digits.
    value = re.sub(r"(?<=:\d{2})[.,]([0-9]+)", lambda m: "." + m[1][:6].ljust(6, "0"), value)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _utc_string(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _reset_from_text(duration: str, now: datetime) -> str | None:
    if re.match(r"^\s*<\s*1\s*m\b|^\s*soon\b", duration, re.IGNORECASE):
        return _utc_string(now + timedelta(seconds=30))
    units = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    matches = _DURATION.findall(duration)
    if not matches:
        return None
    seconds = sum(int(number) * units[unit.lower()] for number, unit in matches)
    return _utc_string(now + timedelta(seconds=seconds))


def _usable_groups(groups: list[Group]) -> list[Group]:
    return [
        group for group in groups
        if any(bucket.remaining_fraction is not None or bucket.disabled for bucket in group.buckets)
    ]


def usage_from_panel(text: str, now: datetime | None = None) -> Usage | None:
    title = text.rfind("Models & Quota")
    if title < 0:
        return None
    now = now or datetime.now(timezone.utc)
    section = text[title:].partition("Within each group,")[0]
    lines = [line.strip() for line in section.splitlines() if line.strip()]
    account = None
    groups: list[Group] = []
    group = None
    bucket = None
    for index, line in enumerate(lines):
        if line.startswith("Account:"):
            account = _label(line.removeprefix("Account:")) or None
        elif line.startswith(_DESCRIPTION):
            if group is None:
                group = Group("Models")
                groups.append(group)
            group.description = _label(line.removeprefix(_DESCRIPTION))
        elif match := _WINDOW.match(line):
            if group is None:
                group = Group("Models")
                groups.append(group)
            window = "weekly" if match[1].lower() == "weekly" else "5h"
            bucket = Window(name=_label(line), window=window)
            group.buckets.append(bucket)
            _read_window_line(bucket, line, now)
        elif index + 1 < len(lines) and lines[index + 1].startswith(_DESCRIPTION):
            group = Group(_label(line))
            groups.append(group)
            bucket = None
        elif bucket is not None:
            _read_window_line(bucket, line, now)

    groups = _usable_groups(groups)
    return Usage(account, groups) if groups else None


def _read_window_line(bucket: Window, line: str, now: datetime) -> None:
    if match := _PERCENTAGE.search(line):
        percent = float(match[1])
        if percent <= 100:
            bucket.remaining_fraction = percent / 100
    if re.search(r"\b(paused|disabled|unavailable|suspended)\b", line, re.IGNORECASE):
        bucket.disabled = True
    if match := _REFRESH.search(line):
        bucket.reset_time = _reset_from_text(match[1], now)


def usage_from_json(data: dict) -> Usage | None:
    groups = []
    raw_groups = data.get("groups")
    if not isinstance(raw_groups, list):
        return None
    for raw_group in raw_groups:
        if not isinstance(raw_group, dict) or not isinstance(raw_group.get("buckets"), list):
            continue
        group = Group(
            _label(raw_group.get("name")) or "Models",
            _label(raw_group.get("description")).removeprefix(_DESCRIPTION).strip(),
        )
        for item in raw_group["buckets"]:
            if not isinstance(item, dict):
                continue
            remaining = _number(item.get("remaining_fraction"))
            reset = iso_reset_time(item.get("reset_time"))
            group.buckets.append(Window(
                name=_label(item.get("name")) or "Quota",
                window=_label(item.get("window")).lower(),
                remaining_fraction=remaining if remaining is not None and remaining <= 1 else None,
                reset_time=_utc_string(reset) if reset is not None else None,
                disabled=item.get("disabled") is True,
            ))
        groups.append(group)
    groups = _usable_groups(groups)
    return Usage(_label(data.get("account")) or None, groups) if groups else None


def credits_from_panel(text: str, *, complete_lines_only: bool = False) -> Credits | None:
    if complete_lines_only:
        text = text.rpartition("\n")[0]
    matches = _CREDITS.findall(text)
    if not matches:
        return None
    value = _label(matches[-1])
    if "not enabled" in value.lower():
        return Credits(None, "Not enabled")
    if match := re.match(r"[\d,]+(?:\.\d+)?", value):
        number = _number(match[0].replace(",", ""))
        if number is not None:
            return Credits(number)
    return None


def credits_from_json(data: dict) -> Credits | None:
    value = _number(data.get("remaining_credits"))
    note = _label(data.get("note")) or None
    return Credits(value, note) if value is not None or note else None
