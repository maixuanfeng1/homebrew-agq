from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator
from uuid import uuid4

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


def _open_trusted_file(path: Path, trusted_root: Path) -> int:
    # Anchor outside the T3 tree so a symlink in the tree cannot redefine its root.
    try:
        parts = (trusted_root.name, *path.relative_to(trusted_root).parts)
    except ValueError:
        raise OSError("Path escapes the trusted directory") from None
    if len(parts) < 2 or ".." in parts:
        raise OSError("Path escapes the trusted directory")
    try:
        anchor = trusted_root.parent.resolve(strict=True)
    except RuntimeError:
        raise OSError("Could not resolve the trusted directory's parent") from None
    if os.name == "nt":
        from ._windows import open_trusted_file

        return open_trusted_file(anchor, parts)
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with contextlib.ExitStack() as stack:
        parent = os.open(anchor, directory_flags)
        stack.callback(os.close, parent)
        for part in parts[:-1]:
            parent = os.open(part, directory_flags, dir_fd=parent)
            stack.callback(os.close, parent)
        return os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)


@contextlib.contextmanager
def _open_regular_file(path: Path, trusted_root: Path | None) -> Iterator[int]:
    if trusted_root is None:
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
    else:
        fd = _open_trusted_file(path, trusted_root)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("Path is not a regular file")
        yield fd
    finally:
        os.close(fd)


def _read_regular_file_bytes(
    path: Path,
    *,
    max_bytes: int = _MAX_JSON_BYTES,
    trusted_root: Path | None = None,
) -> bytes:
    with _open_regular_file(path, trusted_root) as fd:
        if os.fstat(fd).st_size > max_bytes:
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


def _read_json_file(path: Path, *, trusted_root: Path | None = None) -> object:
    raw_bytes = _read_regular_file_bytes(path, trusted_root=trusted_root)
    return json.loads(raw_bytes.decode("utf-8"))


def _parse_enabled(value: object, *, default: bool) -> bool | None:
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
    return None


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
    if os.name != "nt":
        return primary
    try:
        primary.lstat()
    except FileNotFoundError:
        pass
    else:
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
    try:
        raw = _read_json_file(path)
    except FileNotFoundError:
        if not explicit_override and not path.is_symlink():
            return []
        raise ValueError(t("config_invalid", lang)) from None
    except (OSError, ValueError, RecursionError, UnicodeDecodeError):
        raise ValueError(t("config_invalid", lang)) from None

    items = raw.get("profiles") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError(t("config_invalid", lang))

    base_dir = path.parent
    profiles: list[Profile] = []
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise ValueError(t("config_entry_invalid", lang, index=index))
        enabled = _parse_enabled(item.get("enabled"), default=True)
        if enabled is None:
            raise ValueError(t("config_entry_invalid", lang, index=index))
        if not enabled:
            continue
        name = sanitize_label(item.get("name"))
        raw_token = item.get("token_file") or item.get("token_path")
        raw_home = item.get("gemini_home")
        token_path: Path | None = None
        if "token_file" in item or "token_path" in item:
            if not isinstance(raw_token, str) or not raw_token.strip() or "\0" in raw_token:
                raise ValueError(t("config_entry_invalid", lang, index=index))
            token_path = _safe_expand_path(raw_token, base_dir=base_dir)
        elif isinstance(raw_home, str) and raw_home.strip() and "\0" not in raw_home:
            home_path = _safe_expand_path(raw_home, base_dir=base_dir)
            if home_path is not None:
                token_path = home_path / "antigravity-cli" / "antigravity-oauth-token"
        if not name or token_path is None:
            raise ValueError(t("config_entry_invalid", lang, index=index))
        exists = _safe_is_file(token_path)
        profiles.append(
            Profile(
                name=name,
                source="config",
                token_path=token_path,
                missing_token=not exists,
            )
        )
    return profiles


def discover_t3_profiles(t3_userdata: Path | None = None, *, lang: str = "en") -> list[Profile]:
    """Discover enabled T3 Code Antigravity provider instances with isolated token storage."""
    if os.environ.get("AGQ_NO_T3") == "1":
        return []
    base = t3_userdata or (Path.home() / ".t3" / "userdata")
    trusted_root = t3_userdata or base.parent
    settings_path = base / "settings.json"
    try:
        settings = _read_json_file(settings_path, trusted_root=trusted_root)
    except FileNotFoundError:
        return []
    except (OSError, ValueError, RecursionError):
        raise ValueError(t("t3_config_invalid", lang)) from None

    instances = settings.get("providerInstances", {}) if isinstance(settings, dict) else None
    if not isinstance(instances, dict):
        raise ValueError(t("t3_config_invalid", lang))

    providers_root = base / "providers" / "antigravity"
    raw_entries: list[tuple[str, str, Path, bool]] = []
    name_counts: dict[str, int] = {}

    for instance_id, cfg in instances.items():
        if not isinstance(cfg, dict):
            raise ValueError(t("t3_config_invalid", lang))
        if cfg.get("driver") != "antigravity":
            continue
        enabled = _parse_enabled(cfg.get("enabled"), default=False)
        if enabled is None:
            raise ValueError(t("t3_config_invalid", lang))
        if not enabled:
            continue
        safe_id = sanitize_label(instance_id)
        if not safe_id:
            raise ValueError(t("t3_config_invalid", lang))
        try:
            digest = hashlib.sha256(instance_id.encode("utf-8")).hexdigest()
        except UnicodeEncodeError:
            raise ValueError(t("t3_config_invalid", lang)) from None
        instance_dir = providers_root / digest
        token_path = instance_dir / "antigravity-acp" / "antigravity-oauth-token"
        try:
            with _open_regular_file(token_path, trusted_root):
                pass
            missing = False
        except FileNotFoundError:
            missing = True
        except OSError:
            # Keep blocked paths as isolated targets so a rejected path never
            # turns into an implicit query against the system account.
            missing = False
        display_name = sanitize_label(cfg.get("displayName")) or safe_id
        key = display_name.lower()
        name_counts[key] = name_counts.get(key, 0) + 1
        raw_entries.append((instance_id, display_name, token_path, missing))

    profiles: list[Profile] = []
    for instance_id, display_name, token_path, missing in raw_entries:
        final_name = (
            f"{display_name} ({sanitize_label(instance_id)})"
            if name_counts.get(display_name.lower(), 0) > 1
            else display_name
        )
        profiles.append(
            Profile(
                name=final_name,
                source="t3",
                token_path=None if missing else token_path,
                missing_token=missing,
                instance_id=instance_id,
                trusted_root=trusted_root,
            )
        )
    return profiles


def discover_profiles(
    *,
    config_path: Path | None = None,
    t3_userdata: Path | None = None,
    include_unready_t3: bool = False,
    instance_filter: str | None = None,
    lang: str = "en",
) -> list[Profile]:
    """Combine user-configured profiles and T3 Code isolated profiles (config takes precedence)."""
    configured = discover_config_profiles(config_path, lang=lang)
    t3_profiles = discover_t3_profiles(t3_userdata, lang=lang)

    if instance_filter is not None:
        id_matches = [p for p in t3_profiles if p.instance_id and p.instance_id.lower() == instance_filter]
        if id_matches:
            return id_matches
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
            instance_filter=needle,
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


@contextlib.contextmanager
def _temporary_workspace(*, isolated: bool) -> Iterator[Path]:
    if os.name != "nt" or not isolated:
        with tempfile.TemporaryDirectory(prefix="agq-") as path:
            yield Path(path)
        return

    from ._windows import checked_directory, private_directory

    base = Path(os.environ.get("LOCALAPPDATA", ""))
    if not base.is_absolute() or ".." in base.parts:
        raise OSError("LOCALAPPDATA must identify the user profile's local app data directory")
    # Pin the existing ancestors as well as our application directories.
    with contextlib.ExitStack() as stack:
        for parent in reversed((base, *base.parents)):
            stack.enter_context(checked_directory(parent))
        for part in ("agq", "tmp"):
            base /= part
            base.mkdir(exist_ok=True)
            parent_handle = stack.enter_context(checked_directory(base))
        path = base / f"agq-{uuid4().hex}"
        with private_directory(path, parent_handle):
            yield path


def _write_private_file(path: Path, content: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(content)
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
    with _temporary_workspace(isolated=token_path is not None) as tmp_root:
        if os.name != "nt":
            os.chmod(tmp_root, 0o700)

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
        onboarding_candidates: list[tuple[Path, Path | None]] = []
        if onboarding_source is not None:
            onboarding_candidates.append((onboarding_source, None))
        else:
            onboarding_candidates.append((token_path.parent / "cache" / "onboarding.json", trusted_root))
            onboarding_candidates.append((
                Path.home() / ".gemini" / "antigravity-cli" / "cache" / "onboarding.json",
                None,
            ))

        onboarding = None
        for src_onboarding, onboarding_root in onboarding_candidates:
            try:
                parsed = _read_json_file(src_onboarding, trusted_root=onboarding_root)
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
