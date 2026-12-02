from __future__ import annotations

import locale
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta

SUPPORTED_LANGS = ("en", "zh")
_GENERIC_LOCALES = {"", "c", "posix", "utf-8", "utf8", "c.utf-8", "c.utf8"}


def _is_generic_locale(value: str | None) -> bool:
    if not value:
        return True
    cleaned = value.strip().lower()
    return cleaned in _GENERIC_LOCALES or cleaned.startswith(("c.", "posix."))


def _normalize_lang(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = value.strip().lower()
    if _is_generic_locale(cleaned):
        return None
    for part in re.split(r"[:;,]", cleaned):
        primary = part.strip()
        if not primary or _is_generic_locale(primary):
            continue
        if primary.startswith("zh") or primary.startswith("chinese"):
            return "zh"
        if primary.startswith("en") or primary.startswith("english"):
            return "en"
    return None


def _parse_macos_apple_languages(output: str) -> str | None:
    for match in re.finditer(r'"([^"]+)"|([A-Za-z]{2,3}(?:-[A-Za-z0-9]+)*)', output):
        token = match.group(1) or match.group(2)
        detected = _normalize_lang(token)
        if detected:
            return detected
    return None


def _macos_system_language() -> str | None:
    if sys.platform != "darwin":
        return None
    try:
        output = subprocess.check_output(
            ["/usr/bin/defaults", "read", "-g", "AppleLanguages"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=0.5,
        )
    except Exception:
        return None
    return _parse_macos_apple_languages(output)


def _windows_system_language() -> str | None:
    if os.name != "nt":
        return None
    try:
        import ctypes

        lcid = int(ctypes.windll.kernel32.GetUserDefaultUILanguage())
    except Exception:
        return None
    primary_lang_id = lcid & 0x3FF
    if primary_lang_id == 0x04:  # LANG_CHINESE
        return "zh"
    return None


def detect_language(explicit: str | None = None) -> str:
    """Resolve UI language ('zh' or 'en') from CLI flag, env vars, or OS locale."""
    if explicit and explicit != "auto":
        return "zh" if explicit.lower().startswith("zh") else "en"

    env_override = _normalize_lang(os.environ.get("AGQ_LANG"))
    if env_override:
        return env_override

    # Follow POSIX precedence: non-empty LC_ALL overrides LC_MESSAGES, LANGUAGE, and LANG.
    lc_all = os.environ.get("LC_ALL")
    if lc_all is not None and lc_all.strip():
        detected = _normalize_lang(lc_all)
        return detected or "en"

    for var in ("LC_MESSAGES", "LANGUAGE", "LANG"):
        raw = os.environ.get(var)
        if raw is not None and raw.strip():
            detected = _normalize_lang(raw)
            if detected:
                return detected
            if var != "LANGUAGE" and not _is_generic_locale(raw):
                return "en"

    # Check macOS AppleLanguages before locale.getlocale() because Python 3.9 maps C.UTF-8 to en_US.
    mac_lang = _macos_system_language()
    if mac_lang:
        return mac_lang

    try:
        loc = locale.getlocale()[0]
    except Exception:
        loc = None
    detected = _normalize_lang(loc)
    if detected:
        return detected

    win_lang = _windows_system_language()
    if win_lang:
        return win_lang

    return "en"


MESSAGES: dict[str, dict[str, str]] = {
    "en": {
        "title_single": "Antigravity quotas",
        "title_multi": "Antigravity quotas · Multi-Account",
        "account_label": "Account",
        "window_5h": "5-hour limit",
        "window_weekly": "Weekly limit",
        "status_paused": "paused",
        "status_unknown": "unknown",
        "paused_note": "This quota window is currently unavailable",
        "credits_label": "AI Credits",
        "credits_unavailable": "Unavailable",
        "credits_not_enabled": "Not enabled",
        "watch_footer": "Refresh every {interval}s   Ctrl+C to quit",
        "update_available": (
            "agq v{latest} is available (installed v{current}).\n"
            "{url}\n"
            "For Homebrew, run brew update && brew upgrade maixuanfeng1/agq/agq"
        ),
        "spinner_single": "Querying Antigravity quota via official agy CLI...",
        "spinner_multi": "Querying {count} accounts in parallel ({names})...",
        "resets_soon": "Resets soon ({clock})",
        "resets_in": "Resets in {duration} ({clock})",
        "resets_lt_1m": "<1m",
        "missing_token": (
            "Isolated credentials not found. Enable file token storage "
            "(AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1) for this profile and sign in again."
        ),
        "profile_not_found": "Profile '{name}' was not found (available: {available}).",
        "profile_ambiguous": "Profile '{name}' matches multiple accounts ({matches}). Use the exact instance ID.",
        "profile_empty": "--profile cannot be blank.",
        "config_invalid": "Profiles configuration file could not be read or contains invalid JSON.",
        "config_entry_invalid": "Invalid profile at entry {index}. Set a name and a credential path.",
        "t3_config_invalid": "T3 Code settings could not be read or contain invalid provider configuration.",
        "watch_targets_changed": "Query targets changed. Restart agq to use the new settings.",
        "err_interactive_platform": "--interactive requires macOS or Linux. Use --print-mode on this platform.",
        "err_invalid_proxy": "--proxy must be a valid http:// or https:// URL with a hostname.",
        "err_watch_bounds": "--watch must be between 1 and {max_seconds} seconds.",
        "err_staging_io": "Could not prepare isolated credentials ({reason}).",
        "err_unexpected": "Unexpected error while querying this account.",
        "err_cancelled": "Query cancelled.",
        "none": "none",
        "no_groups": "No quota groups returned.",
        "err_no_agy": "Could not find agy. Install the official Antigravity CLI and add it to PATH.",
        "err_eligibility": "agy {command} reported an eligibility check error. Check account access in agy.",
        "err_auth": "agy {command} could not authenticate. Open agy and complete sign-in.",
        "err_network": "agy {command} could not connect. Check the network and proxy settings.",
        "err_failed": "agy {command} failed. Open agy to check the command and the installed CLI version.",
        "err_timeout": "agy {command} timed out after {seconds} seconds.",
        "err_overflow": "agy {command} returned too much output.",
        "err_start": "Could not start the Antigravity CLI.",
        "err_not_json": "agy {command} did not return a JSON command result.",
        "err_not_builtin": "agy {command} did not return a built-in command result.",
        "err_no_usage_json": "Could not read quota data from agy /usage. Check /usage in agy.",
        "err_pty_early_exit": "agy exited before reaching its prompt. Open agy to check setup or sign-in.",
        "err_no_prompt": "agy did not reach its prompt before timing out. Open agy and finish setup or sign-in.",
        "err_no_panel": "Could not read the complete quota panel. Check /usage in agy or try --print-mode.",
        "err_pty_closed": "The agy terminal session closed unexpectedly.",
    },
    "zh": {
        "title_single": "Antigravity 实时额度",
        "title_multi": "Antigravity 实时额度 · 多账号总览",
        "account_label": "账号",
        "window_5h": "5小时窗口",
        "window_weekly": "每周限额",
        "status_paused": "停用",
        "status_unknown": "未知",
        "paused_note": "该额度窗口当前不可用",
        "credits_label": "AI Credits 余额",
        "credits_unavailable": "不可用",
        "credits_not_enabled": "未启用",
        "watch_footer": "每 {interval} 秒自动刷新 · 按 Ctrl+C 退出",
        "update_available": (
            "发现 agq 新版 v{latest}，当前为 v{current}。\n"
            "{url}\n"
            "Homebrew 用户可运行 brew update && brew upgrade maixuanfeng1/agq/agq"
        ),
        "spinner_single": "正在通过官方 agy CLI 查询实时额度...",
        "spinner_multi": "正在并发查询 {count} 个账号实时额度 ({names})...",
        "resets_soon": "即将重置 ({clock})",
        "resets_in": "{duration}后重置 ({clock})",
        "resets_lt_1m": "不到1分钟",
        "missing_token": (
            "尚未生成独立登录凭证。请为该实例配置环境变量 "
            "AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 并重新登录。"
        ),
        "profile_not_found": "未找到名为 '{name}' 的账号配置（当前可用：{available}）。",
        "profile_ambiguous": "账号名 '{name}' 匹配到多个实例（{matches}），请使用精确的实例 ID。",
        "profile_empty": "--profile 不能为空。",
        "config_invalid": "无法读取多账号配置文件，或文件内容不是有效的 JSON。",
        "config_entry_invalid": "第 {index} 项账号配置无效，请填写名称和凭证路径。",
        "t3_config_invalid": "无法读取 T3 Code 设置，或其中的服务商配置无效。",
        "watch_targets_changed": "查询账号已变更。请重新启动 agq 以应用新设置。",
        "err_interactive_platform": "--interactive 仅支持 macOS 和 Linux，当前平台请使用 --print-mode。",
        "err_invalid_proxy": "--proxy 必须是包含主机名的有效 http:// 或 https:// 地址。",
        "err_watch_bounds": "--watch 刷新间隔必须在 1 到 {max_seconds} 秒之间。",
        "err_staging_io": "准备隔离凭证环境失败（{reason}）。",
        "err_unexpected": "查询该账号时发生意外错误。",
        "err_cancelled": "查询已取消。",
        "none": "无",
        "no_groups": "未获取到配额分组数据。",
        "err_no_agy": "未找到官方 agy CLI，请先安装并确认其在 PATH 中。",
        "err_eligibility": "agy {command} 触发地区资格校验错误，请检查当前账号地区或代理节点。",
        "err_auth": "agy {command} 认证失败，请先打开 agy 完成登录。",
        "err_network": "agy {command} 连接失败，请检查网络或代理设置。",
        "err_failed": "agy {command} 执行失败，请直接运行 agy 核对命令和 CLI 版本。",
        "err_timeout": "agy {command} 请求超时（>{seconds} 秒）。",
        "err_overflow": "agy {command} 返回输出过大，已中止读取。",
        "err_start": "无法启动 Antigravity CLI。",
        "err_not_json": "agy {command} 未返回有效的 JSON 结果。",
        "err_not_builtin": "agy {command} 未返回内置命令结果。",
        "err_no_usage_json": "未能从 agy /usage 读取到配额数据，请在 agy 中核对 /usage。",
        "err_pty_early_exit": "agy 在进入交互提示符前已退出，请直接打开 agy 检查初始设置或登录状态。",
        "err_no_prompt": "agy 超时未进入交互提示符，请先打开 agy 完成初始设置或登录。",
        "err_no_panel": "未能读取完整的配额面板，请在 agy 中检查 /usage 或尝试 --print-mode。",
        "err_pty_closed": "agy 终端会话意外关闭。",
    },
}


def t(key: str, lang: str = "en", **kwargs: object) -> str:
    table = MESSAGES.get(lang, MESSAGES["en"])
    template = table.get(key) or MESSAGES["en"].get(key, key)
    return template.format(**kwargs) if kwargs else template


def format_reset_label(reset: datetime | None, now: datetime, lang: str = "en") -> str:
    if reset is None:
        return ""
    try:
        local_reset = reset.astimezone()
        local_now = now.astimezone()
        seconds = int((reset - now).total_seconds())
    except OverflowError:
        return ""

    if lang == "zh":
        try:
            tomorrow = (local_now + timedelta(days=1)).date()
        except OverflowError:
            tomorrow = None
        if local_reset.date() == local_now.date():
            clock = f"今天 {local_reset.strftime('%H:%M')}"
        elif tomorrow is not None and local_reset.date() == tomorrow:
            clock = f"明天 {local_reset.strftime('%H:%M')}"
        else:
            clock = local_reset.strftime("%m-%d %H:%M")
        if seconds <= 0:
            return t("resets_soon", lang, clock=clock)
        if seconds < 60:
            return t("resets_in", lang, duration=t("resets_lt_1m", lang), clock=clock)
        days, remainder = divmod(seconds, 86400)
        hours, remainder = divmod(remainder, 3600)
        minutes = remainder // 60
        parts: list[str] = []
        if days:
            parts.append(f"{days}天")
        if hours:
            parts.append(f"{hours}小时")
        if minutes:
            parts.append(f"{minutes}分")
        duration = "".join(parts) or t("resets_lt_1m", lang)
        return t("resets_in", lang, duration=duration, clock=clock)

    clock = local_reset.strftime("%m-%d %H:%M")
    if seconds <= 0:
        return t("resets_soon", lang, clock=clock)
    days, remainder = divmod(seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes = remainder // 60
    duration = " ".join(
        f"{count}{unit}"
        for count, unit in ((days, "d"), (hours, "h"), (minutes, "m"))
        if count
    )
    return t("resets_in", lang, duration=duration or t("resets_lt_1m", lang), clock=clock)
