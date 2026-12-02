from __future__ import annotations

import codecs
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


_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_DESCRIPTION = "Models within this group:"
_PANEL_FOOTER = "Within each group,"
_WINDOW = re.compile(r"^([A-Za-z0-9-]+(?:\s+[A-Za-z0-9-]+){0,2})\s+Limit\b", re.IGNORECASE)
_STATUS_BAR = re.compile(
    r"(?:\?\s+for\s+shortcuts|\bshift\+tab\b|\bpress\s+esc\b|\besc\s+to\s+close\b)",
    re.IGNORECASE,
)
_BAR_CHARS = r"\u2500-\u259f■□▪▫●○#=+\-"
_PERCENTAGE = re.compile(
    rf"(?:(?:\[[{_BAR_CHARS} ]+\]|[{_BAR_CHARS}]{{2,}})\s+)?"
    r"([0-9]{1,3}(?:[.,][0-9]{1,12})?)\s*%"
)
_DISABLED_STATUS = re.compile(
    r"^(?:status:\s*)?(?:quota\s+)?(paused|disabled|unavailable|suspended)(?:\s*[(.].*)?$",
    re.IGNORECASE,
)
_REFRESH = re.compile(r"Refreshes? in\s+([^\n]+)", re.IGNORECASE)
_DURATION_TOKEN = re.compile(r"(\d+)\s*([dhms])", re.IGNORECASE)
_DURATION_FULL = re.compile(
    r"^\s*\d+\s*[dhms](?:(?:\s*,\s*|\s+and\s+|\s*)\d+\s*[dhms])*\s*\.?\s*$",
    re.IGNORECASE,
)
_CREDITS = re.compile(r"^[ \t]*Remaining AI Credits:[ \t]*([^\r\n]+)", re.MULTILINE | re.IGNORECASE)
_CREDITS_AMOUNT = re.compile(
    r"^(?:(\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?:\s+(?:AI\s+)?credits?)?$",
    re.IGNORECASE,
)
_MAX_RESET_SECONDS = 100 * 365 * 86400
_MAX_ESCAPE_BUFFER = 4096


class TerminalScreen:
    """Minimal ANSI terminal screen buffer that preserves CR, erase, and cursor semantics."""

    def __init__(self, rows: int = 100, cols: int = 220) -> None:
        self.rows = rows
        self.cols = cols
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._pending = ""
        self._lines: list[list[str]] = [[]]
        self._complete: list[bool] = [False]
        self._row = 0
        self._col = 0

    def feed_bytes(self, data: bytes) -> None:
        self.feed_text(self._decoder.decode(data, final=False))

    def finish(self) -> None:
        tail = self._decoder.decode(b"", final=True)
        if tail:
            self.feed_text(tail)

    def _ensure_row(self, row: int) -> None:
        while row >= len(self._lines):
            self._lines.append([])
            self._complete.append(False)
        if len(self._lines) > self.rows:
            overflow = len(self._lines) - self.rows
            del self._lines[:overflow]
            del self._complete[:overflow]
            self._row = max(0, self._row - overflow)

    def _clear_screen(self) -> None:
        self._lines = [[]]
        self._complete = [False]
        self._row = 0
        self._col = 0

    def _move_row(self, new_row: int) -> None:
        if new_row != self._row and self._row < len(self._lines) and self._lines[self._row]:
            self._complete[self._row] = True
        self._row = max(0, min(self.rows - 1, new_row))
        self._ensure_row(self._row)

    def _apply_csi(self, params: str, final: str) -> None:
        if final in ("h", "l"):
            if params in ("?1049", "?1047", "?47"):
                self._clear_screen()
            return
        private = params.startswith(("?", ">", "=", "<"))
        clean_params = params[1:] if private else params
        nums: list[int] = []
        if clean_params:
            for part in clean_params.split(";"):
                if len(part) > 6:
                    return
                nums.append(int(part) if part.isascii() and part.isdigit() else 0)
        first = nums[0] if nums else 0
        if final in ("H", "f"):
            target_row = max(1, nums[0] if len(nums) >= 1 and nums[0] else 1) - 1
            target_col = max(1, nums[1] if len(nums) >= 2 and nums[1] else 1) - 1
            self._move_row(target_row)
            self._col = min(self.cols - 1, target_col)
        elif final == "A":
            self._move_row(self._row - max(1, first))
        elif final == "B":
            self._move_row(self._row + max(1, first))
        elif final == "C":
            self._col = min(self.cols - 1, self._col + max(1, first))
        elif final == "D":
            self._col = max(0, self._col - max(1, first))
        elif final == "E":
            self._move_row(self._row + max(1, first))
            self._col = 0
        elif final == "F":
            self._move_row(self._row - max(1, first))
            self._col = 0
        elif final == "G":
            self._col = max(0, min(self.cols - 1, max(1, first) - 1))
        elif final == "J":
            if first in (2, 3):
                self._clear_screen()
            elif first == 0:
                self._ensure_row(self._row)
                del self._lines[self._row][self._col:]
                self._complete[self._row] = False
                for idx in range(self._row + 1, len(self._lines)):
                    self._lines[idx] = []
                    self._complete[idx] = False
            elif first == 1:
                self._ensure_row(self._row)
                for idx in range(0, self._row):
                    self._lines[idx] = []
                    self._complete[idx] = False
                line = self._lines[self._row]
                for idx in range(min(self._col + 1, len(line))):
                    line[idx] = " "
                self._complete[self._row] = False
        elif final == "K":
            self._ensure_row(self._row)
            line = self._lines[self._row]
            if first == 2:
                self._lines[self._row] = []
            elif first == 1:
                for idx in range(min(self._col + 1, len(line))):
                    line[idx] = " "
            else:
                del line[self._col:]
            self._complete[self._row] = False

    def feed_text(self, text: str) -> None:
        buf = self._pending + text
        self._pending = ""
        index = 0
        length = len(buf)
        while index < length:
            ch = buf[index]
            if ch == "\x1b":
                if index + 1 >= length:
                    self._pending = buf[index:]
                    break
                nxt = buf[index + 1]
                if nxt == "[":
                    pos = index + 2
                    while pos < length and 0x20 <= ord(buf[pos]) <= 0x3F:
                        pos += 1
                    if pos >= length:
                        if length - index <= _MAX_ESCAPE_BUFFER:
                            self._pending = buf[index:]
                        break
                    if 0x40 <= ord(buf[pos]) <= 0x7E:
                        self._apply_csi(buf[index + 2:pos], buf[pos])
                        index = pos + 1
                    else:
                        index += 2
                    continue
                if nxt == "]":
                    pos = index + 2
                    end_pos = -1
                    while pos < length:
                        if buf[pos] == "\x07":
                            end_pos = pos + 1
                            break
                        if buf[pos] == "\x1b" and pos + 1 < length and buf[pos + 1] == "\\":
                            end_pos = pos + 2
                            break
                        pos += 1
                    if end_pos == -1:
                        if length - index <= _MAX_ESCAPE_BUFFER:
                            self._pending = buf[index:]
                        break
                    index = end_pos
                    continue
                if nxt in ("P", "_", "^", "X"):
                    pos = index + 2
                    end_pos = -1
                    while pos < length:
                        if buf[pos] == "\x1b" and pos + 1 < length and buf[pos + 1] == "\\":
                            end_pos = pos + 2
                            break
                        pos += 1
                    if end_pos == -1:
                        if length - index <= _MAX_ESCAPE_BUFFER:
                            self._pending = buf[index:]
                        break
                    index = end_pos
                    continue
                if 0x40 <= ord(nxt) <= 0x5F:
                    index += 2
                    continue
                index += 1
                continue
            if ch == "\r":
                self._col = 0
                self._ensure_row(self._row)
                self._complete[self._row] = False
            elif ch == "\n":
                self._ensure_row(self._row)
                self._complete[self._row] = True
                self._row += 1
                self._col = 0
                self._ensure_row(self._row)
            elif ch == "\b":
                self._col = max(0, self._col - 1)
            elif ch == "\t":
                self._col = min(self.cols - 1, (self._col // 8 + 1) * 8)
            elif _CONTROLS.match(ch):
                pass
            else:
                if self._col >= self.cols:
                    self._ensure_row(self._row)
                    self._complete[self._row] = True
                    self._row += 1
                    self._col = 0
                self._ensure_row(self._row)
                line = self._lines[self._row]
                if self._col >= len(line):
                    line.extend(" " * (self._col - len(line) + 1))
                line[self._col] = ch
                self._complete[self._row] = False
                self._col += 1
            index += 1

    def text(self, *, complete_lines_only: bool = False) -> str:
        rendered: list[str] = []
        for idx, line in enumerate(self._lines):
            if complete_lines_only and not self._complete[idx]:
                continue
            rendered.append("".join(line).rstrip())
        return "\n".join(rendered)


def clean_terminal(text: str) -> str:
    screen = TerminalScreen(rows=max(100, text.count("\n") + 2), cols=4096)
    screen.feed_text(text)
    return screen.text()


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
    if parsed.tzinfo is None:
        return None
    try:
        parsed.astimezone(timezone.utc)
    except OverflowError:
        return None
    return parsed


def _utc_string(value: datetime) -> str | None:
    try:
        return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    except OverflowError:
        return None


def _reset_from_text(duration: str, now: datetime) -> str | None:
    if re.match(r"^\s*(?:<\s*1\s*m\b|soon\b)\s*\.?\s*$", duration, re.IGNORECASE):
        try:
            return _utc_string(now + timedelta(seconds=30))
        except OverflowError:
            return None
    if not _DURATION_FULL.fullmatch(duration):
        return None
    units = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    matches = _DURATION_TOKEN.findall(duration)
    if not matches or any(len(number) > 10 for number, _ in matches):
        return None
    seconds = sum(int(number) * units[unit.lower()] for number, unit in matches)
    if seconds > _MAX_RESET_SECONDS:
        return None
    try:
        return _utc_string(now + timedelta(seconds=seconds))
    except OverflowError:
        return None


def _normalize_window(label: str) -> str:
    normalized = " ".join(label.lower().split())
    if normalized == "weekly":
        return "weekly"
    if normalized in ("five hour", "5-hour", "5 hour", "5h"):
        return "5h"
    return normalized


def _usable_groups(groups: list[Group]) -> list[Group]:
    return [
        group for group in groups
        if any(bucket.remaining_fraction is not None or bucket.disabled for bucket in group.buckets)
    ]


def usage_from_panel(
    text: str, now: datetime | None = None, *, require_complete: bool = False
) -> Usage | None:
    title = text.rfind("Models & Quota")
    if title < 0:
        return None
    tail = text[title:]
    section, footer, _ = tail.partition(_PANEL_FOOTER)
    if require_complete and not footer:
        return None
    now = now or datetime.now(timezone.utc)
    lines = [line.strip() for line in section.splitlines() if line.strip()]
    account = None
    groups: list[Group] = []
    group = None
    bucket = None
    for index, line in enumerate(lines):
        if _STATUS_BAR.search(line):
            bucket = None
        elif line.startswith("Account:"):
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
            window = _normalize_window(match[1])
            bucket = Window(name=_label(line), window=window)
            group.buckets.append(bucket)
            remainder = re.sub(r"^\s*Remaining\b", "", line[match.end():], flags=re.IGNORECASE)
            _read_window_line(bucket, remainder.lstrip(" :\t"), now)
        elif index + 1 < len(lines) and lines[index + 1].startswith(_DESCRIPTION):
            group = Group(_label(line))
            groups.append(group)
            bucket = None
        elif bucket is not None:
            _read_window_line(bucket, line, now)

    groups = _usable_groups(groups)
    return Usage(account, groups) if groups else None


def _read_window_line(bucket: Window, line: str, now: datetime) -> None:
    if not line:
        return
    if bucket.remaining_fraction is None and not bucket.disabled:
        if match := _PERCENTAGE.fullmatch(line):
            percent = float(match[1].replace(",", "."))
            if percent <= 100:
                bucket.remaining_fraction = percent / 100
        elif _DISABLED_STATUS.fullmatch(line):
            bucket.disabled = True
    if bucket.reset_time is None and (match := _REFRESH.search(line)):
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
                window=_normalize_window(_label(item.get("window"))),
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
    if re.match(r"^not enabled(?:\s*[(.].*)?$", value, re.IGNORECASE):
        return Credits(None, "Not enabled")
    if match := _CREDITS_AMOUNT.fullmatch(value):
        number = _number(match[0].split()[0].replace(",", ""))
        if number is not None:
            return Credits(number)
    return None


def credits_from_json(data: dict) -> Credits | None:
    value = _number(data.get("remaining_credits"))
    note = _label(data.get("note")) or None
    if value is None and note and note.lower() == "unavailable":
        return None
    return Credits(value, note) if value is not None or note else None
