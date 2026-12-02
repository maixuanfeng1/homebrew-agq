from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
import time
from contextlib import suppress
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urljoin
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

_RELEASES_URL = "https://github.com/maixuanfeng1/homebrew-agq/releases"
RELEASE_VERSION_URL = f"{_RELEASES_URL}/tag/v"
_VERSION = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")
_CACHE_TTL = 24 * 60 * 60
_FAILURE_TTL = 15 * 60
_NOTICE_BUDGET = 1.0


def _version_parts(value: object) -> tuple[int, int, int] | None:
    match = _VERSION.fullmatch(value) if isinstance(value, str) else None
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # The version is in Location. There is no need to fetch the release page.
        return None


def _fetch_latest_version(proxy: str | None, direct: bool) -> str | None:
    proxy_settings = None
    if direct:
        proxy_settings = {}
    elif proxy is not None:
        proxy_settings = {"http": proxy, "https": proxy}
    request = Request(f"{_RELEASES_URL}/latest", headers={"User-Agent": "agq"}, method="HEAD")
    try:
        opener = build_opener(ProxyHandler(proxy_settings), _NoRedirect())
        with opener.open(request, timeout=2):
            return None
    except HTTPError as response:
        with response:
            if response.code not in (301, 302, 303, 307, 308):
                return None
            location = response.headers.get("Location", "")
    except (OSError, ValueError, HTTPException):
        return None

    try:
        target = urljoin(request.full_url, location)
    except ValueError:
        return None
    if target.startswith(RELEASE_VERSION_URL):
        version = target.removeprefix(RELEASE_VERSION_URL)
        if _version_parts(version) is not None:
            return version
    return None


def _cache_path() -> Path:
    xdg = Path(os.environ.get("XDG_CACHE_HOME", ""))
    if xdg.is_absolute():
        root = xdg / "agq"
    elif os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA", ""))
        if not local.is_absolute():
            local = Path.home() / "AppData" / "Local"
        root = local / "agq" / "cache"
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Caches" / "agq"
    else:
        root = Path.home() / ".cache" / "agq"
    return root / "updates.json"


def _read_cache(path: Path) -> tuple[str | None, int] | None:
    try:
        with path.open("rb") as stream:
            data = json.loads(stream.read(4096))
        version, checked_at = data["version"], data["checked_at"]
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None
    if type(checked_at) is int and (version is None or _version_parts(version) is not None):
        return version, checked_at
    return None


def _write_cache(path: Path, version: str | None) -> None:
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix="updates-", delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump({"version": version, "checked_at": int(time.time())}, stream)
        temporary.replace(path)
    except OSError:
        pass
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)


def _latest_version(proxy: str | None, direct: bool) -> str | None:
    try:
        path = _cache_path()
    except (OSError, RuntimeError):
        path = None
    cached = _read_cache(path) if path is not None else None
    if cached is not None:
        version, checked_at = cached
        ttl = _CACHE_TTL if version is not None else _FAILURE_TTL
        if 0 <= int(time.time()) - checked_at < ttl:
            return version
    version = _fetch_latest_version(proxy, direct)
    if path is not None:
        _write_cache(path, version)
    return version


class UpdateCheck:
    """Check for an update in parallel with the first quota query."""

    def __init__(self, installed: str, *, proxy: str | None, direct: bool) -> None:
        self._new_version: str | None = None
        self._deadline = time.monotonic() + _NOTICE_BUDGET
        self._worker: threading.Thread | None = threading.Thread(
            target=self._check, args=(installed, proxy, direct), daemon=True
        )
        try:
            self._worker.start()
        except RuntimeError:
            self._worker = None

    def _check(self, installed: str, proxy: str | None, direct: bool) -> None:
        current = _version_parts(installed)
        if current is None:
            return
        latest = _latest_version(proxy, direct)
        latest_parts = _version_parts(latest)
        if latest_parts is not None and latest_parts > current:
            self._new_version = latest

    def result(self) -> tuple[bool, str | None]:
        if self._worker is not None:
            self._worker.join(timeout=max(0.0, self._deadline - time.monotonic()))
            if self._worker.is_alive():
                return False, None
        return True, self._new_version
