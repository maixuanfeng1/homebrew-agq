from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from .i18n import t

_ONBOARDING_FLAGS = (
    "consumerOnboardingComplete",
    "enterpriseOnboardingComplete",
    "onboardingComplete",
)
_MAX_JSON_BYTES = 1024 * 1024  # 1 MiB
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?><=]*[ -/]*[@-~]|\x1b[@-Z\\-_]"
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def sanitize_label(value: object, *, max_len: int = 128) -> str | None:
    """Strip ANSI escapes and control characters from display labels/emails."""
    if not isinstance(value, str):
        return None
    cleaned = _ANSI_ESCAPE_RE.sub("", value)
    cleaned = _CONTROL_CHARS_RE.sub(" ", cleaned)
    cleaned = " ".join(cleaned.split()).strip()
    if not cleaned:
        return None
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip()
    return cleaned or None


def _safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _safe_expand_path(raw: str, *, base_dir: Path | None = None) -> Path | None:
    try:
        expanded = Path(raw.strip()).expanduser()
    except (OSError, RuntimeError):
        return None
    if not expanded.is_absolute() and base_dir is not None:
        expanded = base_dir / expanded
    return expanded


def _is_within_root(candidate: Path, trusted_root: Path) -> bool:
    try:
        if candidate.is_symlink():
            return False
        resolved_candidate = candidate.resolve()
        resolved_root = trusted_root.resolve()
        resolved_candidate.relative_to(resolved_root)
        return True
    except (OSError, ValueError, RuntimeError):
        return False


def _read_regular_file_bytes(
    path: Path,
    *,
    max_bytes: int = _MAX_JSON_BYTES,
    trusted_root: Path | None = None,
) -> bytes:
    if trusted_root is not None and not _is_within_root(path, trusted_root):
        raise OSError("Token path escapes trusted profile directory")
    flags = os.O_RDONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    if trusted_root is not None and hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("Token path is not a regular file")
        if st.st_size > max_bytes:
            raise OSError("Token file exceeds maximum supported size")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise OSError("Token file exceeds maximum supported size")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _read_json_file(path: Path, *, max_bytes: int = _MAX_JSON_BYTES) -> object:
    raw_bytes = _read_regular_file_bytes(path, max_bytes=max_bytes)
    return json.loads(raw_bytes.decode("utf-8"))


def _parse_enabled(value: object, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("false", "0", "no", "off"):
            return False
        if low in ("true", "1", "yes", "on"):
            return True
    return default


@dataclass(frozen=True)
class Profile:
    name: str | None
    source: str  # "system" | "config" | "t3"
    token_path: Path | None = None
    account_hint: str | None = None
    missing_token: bool = False
    instance_id: str | None = None
    trusted_root: Path | None = None


def default_config_path() -> Path:
    override = os.environ.get("AGQ_CONFIG")
    if override:
        expanded = _safe_expand_path(override)
        if expanded is not None:
            return expanded
        return Path(override)
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        expanded = _safe_expand_path(xdg)
        if expanded is not None:
            return expanded / "agq" / "profiles.json"
    primary = Path.home() / ".config" / "agq" / "profiles.json"
    if _safe_is_file(primary) or os.name != "nt":
        return primary
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "agq" / "profiles.json"
    return primary


def read_token_email_from_bytes(raw_bytes: bytes) -> str | None:
    """Read only the non-secret email identifier from OAuth token bytes."""
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (ValueError, RecursionError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    email = sanitize_label(data.get("id_token_email"), max_len=254)
    if email and "@" in email and " " not in email:
        return email
    return None


def read_token_email(token_path: Path | None, *, trusted_root: Path | None = None) -> str | None:
    """Read only the non-secret email identifier from an OAuth token file."""
    if token_path is None:
        return None
    try:
        raw_bytes = _read_regular_file_bytes(token_path, trusted_root=trusted_root)
    except OSError:
        return None
    return read_token_email_from_bytes(raw_bytes)


def discover_config_profiles(config_path: Path | None = None, *, lang: str = "en") -> list[Profile]:
    """Load user-defined isolated profiles from ~/.config/agq/profiles.json."""
    explicit_override = config_path is None and bool(os.environ.get("AGQ_CONFIG"))
    path = config_path or default_config_path()
    if not _safe_is_file(path):
        if explicit_override:
            raise ValueError(t("config_invalid", lang))
        return []
    try:
        raw = _read_json_file(path)
    except (OSError, ValueError, RecursionError, UnicodeDecodeError):
        raise ValueError(t("config_invalid", lang)) from None

    items = raw.get("profiles") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError(t("config_invalid", lang))

    base_dir = path.parent
    profiles: list[Profile] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if not _parse_enabled(item.get("enabled"), default=True):
            continue
        name = sanitize_label(item.get("name"))
        raw_token = item.get("token_file") or item.get("token_path")
        raw_home = item.get("gemini_home")
        token_path: Path | None = None
        if isinstance(raw_token, str) and raw_token.strip():
            token_path = _safe_expand_path(raw_token, base_dir=base_dir)
        elif isinstance(raw_home, str) and raw_home.strip():
            home_path = _safe_expand_path(raw_home, base_dir=base_dir)
            if home_path is not None:
                token_path = home_path / "antigravity-cli" / "antigravity-oauth-token"
        if not name or token_path is None:
            continue
        exists = _safe_is_file(token_path)
        profiles.append(
            Profile(
                name=name,
                source="config",
                token_path=token_path if exists else None,
                account_hint=read_token_email(token_path) if exists else None,
                missing_token=not exists,
            )
        )
    return profiles


def discover_t3_profiles(t3_userdata: Path | None = None) -> list[Profile]:
    """Discover enabled T3 Code Antigravity provider instances with isolated token storage."""
    if os.environ.get("AGQ_NO_T3") == "1":
        return []
    base = t3_userdata or (Path.home() / ".t3" / "userdata")
    settings_path = base / "settings.json"
    if not _safe_is_file(settings_path):
        return []
    try:
        settings = _read_json_file(settings_path)
    except (OSError, ValueError, RecursionError, UnicodeDecodeError):
        return []

    instances = settings.get("providerInstances") if isinstance(settings, dict) else None
    if not isinstance(instances, dict):
        return []

    providers_root = base / "providers" / "antigravity"
    raw_entries: list[tuple[str, str, Path, Path, bool]] = []
    name_counts: dict[str, int] = {}

    for instance_id, cfg in instances.items():
        if not isinstance(instance_id, str) or not isinstance(cfg, dict):
            continue
        if cfg.get("driver") != "antigravity" or not _parse_enabled(cfg.get("enabled"), default=False):
            continue
        safe_id = sanitize_label(instance_id)
        if not safe_id:
            continue
        digest = hashlib.sha256(instance_id.encode("utf-8")).hexdigest()
        instance_dir = providers_root / digest
        token_path = instance_dir / "antigravity-acp" / "antigravity-oauth-token"
        exists = _safe_is_file(token_path) and _is_within_root(token_path, instance_dir)
        display_name = sanitize_label(cfg.get("displayName")) or safe_id
        key = display_name.lower()
        name_counts[key] = name_counts.get(key, 0) + 1
        raw_entries.append((safe_id, display_name, instance_dir, token_path, exists))

    profiles: list[Profile] = []
    for safe_id, display_name, instance_dir, token_path, exists in raw_entries:
        final_name = (
            f"{display_name} ({safe_id})"
            if name_counts.get(display_name.lower(), 0) > 1
            else display_name
        )
        profiles.append(
            Profile(
                name=final_name,
                source="t3",
                token_path=token_path if exists else None,
                account_hint=read_token_email(token_path, trusted_root=instance_dir) if exists else None,
                missing_token=not exists,
                instance_id=safe_id,
                trusted_root=instance_dir,
            )
        )
    return profiles


def discover_profiles(
    *,
    config_path: Path | None = None,
    t3_userdata: Path | None = None,
    include_unready_t3: bool = False,
    lang: str = "en",
) -> list[Profile]:
    """Combine user-configured profiles and T3 Code isolated profiles (config takes precedence)."""
    configured = discover_config_profiles(config_path, lang=lang)
    t3_profiles = discover_t3_profiles(t3_userdata)

    merged: list[Profile] = list(configured)
    configured_names = {p.name.lower() for p in configured if p.name}
    if include_unready_t3 or any(not p.missing_token for p in t3_profiles):
        for profile in t3_profiles:
            key = (profile.name or "").lower()
            if key and key not in configured_names:
                merged.append(profile)
    return merged


def resolve_targets(
    *,
    profile_filter: str | None = None,
    force_system: bool = False,
    lang: str = "en",
    config_path: Path | None = None,
    t3_userdata: Path | None = None,
) -> list[Profile]:
    """Resolve the list of target accounts to query."""
    if force_system:
        return [Profile(name=None, source="system")]

    if profile_filter is not None:
        needle = profile_filter.strip().lower()
        if not needle:
            raise ValueError(t("profile_empty", lang))
        catalog = discover_profiles(
            config_path=config_path,
            t3_userdata=t3_userdata,
            include_unready_t3=True,
            lang=lang,
        )
        # Prefer exact instance_id match first so display names cannot shadow an instance ID.
        id_matches = [p for p in catalog if p.instance_id and p.instance_id.lower() == needle]
        if len(id_matches) == 1:
            return id_matches
        if len(id_matches) > 1:
            matches = ", ".join(p.name or p.instance_id or p.source for p in id_matches)
            raise ValueError(t("profile_ambiguous", lang, name=profile_filter, matches=matches))

        name_matches = [p for p in catalog if p.name and p.name.lower() == needle]
        if len(name_matches) == 1:
            return name_matches
        if len(name_matches) > 1:
            matches = ", ".join(
                f"{p.name} ({p.instance_id})" if p.instance_id else (p.name or p.source)
                for p in name_matches
            )
            raise ValueError(t("profile_ambiguous", lang, name=profile_filter, matches=matches))

        names = ", ".join(p.name for p in catalog if p.name) or t("none", lang)
        raise ValueError(t("profile_not_found", lang, name=profile_filter, available=names))

    available = discover_profiles(
        config_path=config_path,
        t3_userdata=t3_userdata,
        include_unready_t3=False,
        lang=lang,
    )
    if available:
        return available

    return [Profile(name=None, source="system")]


def _windows_private_temp_base() -> str | None:
    if os.name != "nt":
        return None
    local_app_data = (os.environ.get("LOCALAPPDATA") or "").strip()
    if not local_app_data:
        return None
    base = Path(local_app_data) / "agq" / "tmp"
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return str(base)


def _restrict_windows_acl(target: Path) -> None:
    if os.name != "nt":
        return
    username = (os.environ.get("USERNAME") or "").strip()
    domain = (os.environ.get("USERDOMAIN") or "").strip()
    principal = f"{domain}\\{username}" if domain and username else username
    if not principal:
        return
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    icacls = Path(system_root) / "System32" / "icacls.exe"
    if not icacls.is_file():
        return
    try:
        subprocess.run(
            [str(icacls), str(target), "/inheritance:r", "/grant:r", f"{principal}:(OI)(CI)F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
    except OSError:
        pass


def _write_private_file(path: Path, content: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(path, flags, 0o600)
    try:
        os.write(fd, content)
    finally:
        os.close(fd)
    if os.name != "nt":
        os.chmod(path, 0o600)


@contextlib.contextmanager
def staged_profile_env(
    token_path: Path | None,
    *,
    onboarding_source: Path | None = None,
    trusted_root: Path | None = None,
    metadata: dict[str, str | None] | None = None,
) -> Iterator[tuple[dict[str, str], Path]]:
    """Create a temporary workspace and, for isolated profiles, a staged HOME/GEMINI_HOME."""
    temp_base = _windows_private_temp_base() if token_path is not None else None
    with tempfile.TemporaryDirectory(prefix="agq-", dir=temp_base) as tmp_root_str:
        tmp_root = Path(tmp_root_str)
        if os.name != "nt":
            os.chmod(tmp_root, 0o700)
        elif token_path is not None:
            _restrict_windows_acl(tmp_root)

        if token_path is None:
            yield {}, tmp_root.resolve()
            return

        # Read and validate the source token once to avoid TOCTOU between email inspection and staging.
        token_bytes = _read_regular_file_bytes(token_path, trusted_root=trusted_root)
        if metadata is not None:
            metadata["account_hint"] = read_token_email_from_bytes(token_bytes)

        gemini_dir = tmp_root / ".gemini"
        cli_dir = gemini_dir / "antigravity-cli"
        work_dir = tmp_root / "workspace"
        cli_dir.mkdir(parents=True, exist_ok=True)
        work_dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(gemini_dir, 0o700)
            os.chmod(cli_dir, 0o700)
            os.chmod(work_dir, 0o700)

        dst_token = cli_dir / "antigravity-oauth-token"
        _write_private_file(dst_token, token_bytes)

        # Preserve completed onboarding boolean flags: check profile-local cache first, then system cache.
        onboarding_candidates: list[Path] = []
        if onboarding_source is not None:
            onboarding_candidates.append(onboarding_source)
        else:
            onboarding_candidates.append(token_path.parent / "cache" / "onboarding.json")
            onboarding_candidates.append(
                Path.home() / ".gemini" / "antigravity-cli" / "cache" / "onboarding.json"
            )

        onboarding = None
        for src_onboarding in onboarding_candidates:
            if not _safe_is_file(src_onboarding):
                continue
            try:
                parsed = _read_json_file(src_onboarding)
            except (OSError, ValueError, RecursionError, UnicodeDecodeError):
                continue
            if isinstance(parsed, dict) and parsed.get("onboardingComplete") is True:
                onboarding = parsed
                break

        if isinstance(onboarding, dict):
            state = {
                flag: onboarding[flag]
                for flag in _ONBOARDING_FLAGS
                if isinstance(onboarding.get(flag), bool)
            }
            cache_dir = cli_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                os.chmod(cache_dir, 0o700)
            _write_private_file(cache_dir / "onboarding.json", json.dumps(state).encode("utf-8"))

        extra_env = {
            "HOME": str(tmp_root),
            "GEMINI_HOME": str(gemini_dir),
            "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1",
        }
        if os.name == "nt":
            extra_env["USERPROFILE"] = str(tmp_root)
        yield extra_env, work_dir.resolve()
