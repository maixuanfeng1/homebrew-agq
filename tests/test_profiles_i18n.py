from __future__ import annotations

import hashlib
import io
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from agq.cli import main
from agq.i18n import (
    MESSAGES,
    _macos_system_language,
    _normalize_lang,
    _parse_macos_apple_languages,
    detect_language,
    format_reset_label,
)
from agq.profiles import (
    Profile,
    _read_regular_file_bytes,
    discover_config_profiles,
    discover_profiles,
    discover_t3_profiles,
    read_token_email,
    resolve_targets,
    sanitize_label,
    staged_profile_env,
)
from agq.quota import Credits, Group, Usage, Window


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class I18nTest(unittest.TestCase):
    def test_en_and_zh_tables_have_matching_keys_and_placeholders(self):
        en_keys = set(MESSAGES["en"])
        zh_keys = set(MESSAGES["zh"])
        self.assertEqual(en_keys, zh_keys)
        placeholder_re = re.compile(r"\{[a-zA-Z0-9_]+\}")
        for key in en_keys:
            en_ph = set(placeholder_re.findall(MESSAGES["en"][key]))
            zh_ph = set(placeholder_re.findall(MESSAGES["zh"][key]))
            self.assertEqual(en_ph, zh_ph, f"Placeholder mismatch for key {key!r}")

    def test_explicit_and_env_override_take_precedence(self):
        with patch.dict(os.environ, {"AGQ_LANG": "zh", "LANG": "en_US.UTF-8"}, clear=True):
            self.assertEqual(detect_language("en"), "en")
            self.assertEqual(detect_language("zh"), "zh")
            self.assertEqual(detect_language("auto"), "zh")

    def test_posix_locale_and_lc_all_precedence(self):
        with patch.dict(os.environ, {"LANG": "zh_CN.UTF-8"}, clear=True):
            self.assertEqual(detect_language("auto"), "zh")
        with patch.dict(os.environ, {"LANG": "en_US.UTF-8"}, clear=True):
            self.assertEqual(detect_language("auto"), "en")
        with patch.dict(os.environ, {"LC_ALL": "fr_FR.UTF-8"}, clear=True):
            self.assertEqual(detect_language("auto"), "en")
        # POSIX: LC_ALL=C must override LANG=zh_CN.UTF-8.
        with patch.dict(os.environ, {"LC_ALL": "C", "LANG": "zh_CN.UTF-8"}, clear=True), \
             patch("agq.i18n._macos_system_language", return_value="zh"):
            self.assertEqual(detect_language("auto"), "en")

    def test_macos_fallback_works_even_when_py39_getlocale_returns_en_us(self):
        with patch.dict(os.environ, {"LANG": "C.UTF-8"}, clear=True), \
             patch("agq.i18n.locale.getlocale", return_value=("en_US", "UTF-8")), \
             patch("agq.i18n._macos_system_language", return_value="zh"):
            self.assertEqual(detect_language("auto"), "zh")

    def test_macos_defaults_uses_absolute_path_and_parses_formats(self):
        self.assertEqual(_parse_macos_apple_languages('(\n    "zh-Hans-CN",\n    "en-US"\n)\n'), "zh")
        self.assertEqual(_parse_macos_apple_languages("(\n    en,\n    zh-Hans\n)\n"), "en")
        self.assertEqual(_parse_macos_apple_languages("()"), None)
        with patch("agq.i18n.sys.platform", "darwin"), \
             patch("agq.i18n.subprocess.check_output", return_value='("zh-Hans-CN")') as mock_run:
            self.assertEqual(_macos_system_language(), "zh")
            self.assertEqual(mock_run.call_args[0][0][0], "/usr/bin/defaults")

    def test_normalize_lang_handles_windows_names_and_lists(self):
        self.assertEqual(_normalize_lang("Chinese (Simplified)_China"), "zh")
        self.assertEqual(_normalize_lang("zh_CN:en_US"), "zh")
        self.assertEqual(_normalize_lang("C:zh_CN"), "zh")
        self.assertIsNone(_normalize_lang("C.UTF-8"))
        with patch.dict(os.environ, {"LANGUAGE": "ja_JP:zh_CN", "LANG": "en_US"}, clear=True):
            self.assertEqual(detect_language("auto"), "zh")
        self.assertEqual(_parse_macos_apple_languages('("ja-JP", "zh-Hans-CN")'), "zh")

    def test_reset_label_formats_english_chinese_and_under_one_minute(self):
        now = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        target = datetime(2026, 12, 1, 12, 30, tzinfo=timezone.utc)
        self.assertIn("Resets in 2h 30m", format_reset_label(target, now, "en"))
        self.assertIn("2小时30分后重置", format_reset_label(target, now, "zh"))

        soon = datetime(2026, 12, 1, 10, 0, 30, tzinfo=timezone.utc)
        self.assertIn("Resets in <1m", format_reset_label(soon, now, "en"))
        self.assertIn("不到1分钟后重置", format_reset_label(soon, now, "zh"))


class ProfilesTest(unittest.TestCase):
    def test_discover_config_profiles_resolves_paths_without_reading_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tok_dir = root / "tokens"
            tok_dir.mkdir()
            token_a = tok_dir / "tok-a"
            token_a.write_text(json.dumps({"id_token_email": "alice@example.invalid", "token": {}}))
            cfg = root / "profiles.json"
            cfg.write_text(json.dumps({
                "profiles": [
                    {"name": "work", "token_file": "tokens/tok-a"},
                    {"name": "missing", "token_file": "tokens/nonexistent"},
                    {"name": "disabled-bool", "token_file": str(token_a), "enabled": False},
                    {"name": "disabled-str", "token_file": str(token_a), "enabled": "false"},
                ]
            }))

            with patch("agq.profiles._read_regular_file_bytes", wraps=_read_regular_file_bytes) as read:
                profiles = discover_config_profiles(cfg)
            read.assert_called_once_with(cfg, trusted_root=None)
            self.assertEqual([p.name for p in profiles], ["work", "missing"])
            self.assertEqual(profiles[0].token_path, token_a)
            self.assertIsNone(profiles[0].account_hint)
            self.assertFalse(profiles[0].missing_token)
            self.assertTrue(profiles[1].missing_token)
            self.assertEqual(read_token_email(token_a), "alice@example.invalid")

    def test_invalid_explicit_config_raises_instead_of_silent_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text("{not-json", encoding="utf-8")
            with patch.dict(os.environ, {"AGQ_CONFIG": str(bad), "AGQ_NO_T3": "1"}):
                with self.assertRaises(ValueError):
                    resolve_targets(lang="en")
                bad.write_text('{"profiles":[{"name":"work","token_flie":"missing"}]}')
                with self.assertRaisesRegex(ValueError, "entry 1"):
                    resolve_targets(lang="en")

    def test_invalid_t3_settings_raise_instead_of_silent_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "settings.json").write_text('{"providerInstances":[]}')
            with self.assertRaisesRegex(ValueError, "T3 Code settings"):
                resolve_targets(config_path=root / "missing.json", t3_userdata=root)

    def test_discover_t3_profiles_disambiguates_duplicate_names_and_blocks_symlink_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside-secret"
            outside.write_text(json.dumps({"id_token_email": "escape@example.invalid"}))

            t3_dir = root / "t3"
            t3_dir.mkdir()
            (t3_dir / "settings.json").write_text(json.dumps({
                "providerInstances": {
                    "antigravity": {"driver": "antigravity", "displayName": "Work", "enabled": True},
                    "antigravity_2": {"driver": "antigravity", "displayName": "work", "enabled": True},
                    "antigravity_3": {"driver": "antigravity", "displayName": "escaped", "enabled": True},
                    "other": {"driver": "codex", "displayName": "ignored", "enabled": True},
                }
            }))
            h1 = hashlib.sha256(b"antigravity").hexdigest()
            tok1 = t3_dir / "providers" / "antigravity" / h1 / "antigravity-acp" / "antigravity-oauth-token"
            tok1.parent.mkdir(parents=True)
            tok1.write_text(json.dumps({"id_token_email": "a@example.invalid"}))

            h2 = hashlib.sha256(b"antigravity_2").hexdigest()
            tok2 = t3_dir / "providers" / "antigravity" / h2 / "antigravity-acp" / "antigravity-oauth-token"
            tok2.parent.mkdir(parents=True)
            tok2.write_text(json.dumps({"id_token_email": "b@example.invalid"}))

            h3 = hashlib.sha256(b"antigravity_3").hexdigest()
            tok3 = t3_dir / "providers" / "antigravity" / h3 / "antigravity-acp" / "antigravity-oauth-token"
            tok3.parent.mkdir(parents=True)
            if os.name != "nt":
                tok3.symlink_to(outside)

            profiles = discover_t3_profiles(t3_dir)
            names = [p.name for p in profiles]
            self.assertIn("Work (antigravity)", names)
            self.assertIn("work (antigravity_2)", names)
            if os.name != "nt":
                escaped = next(p for p in profiles if p.instance_id == "antigravity_3")
                self.assertEqual(escaped.source, "t3")
                with self.assertRaises(OSError):
                    with staged_profile_env(escaped.token_path, trusted_root=escaped.trusted_root):
                        self.fail("Should not stage an escaped token")

            resolved = resolve_targets(
                profile_filter="antigravity_2",
                config_path=root / "none.json",
                t3_userdata=t3_dir,
            )
            self.assertEqual(len(resolved), 1)
            self.assertEqual(resolved[0].instance_id, "antigravity_2")

    def test_t3_instance_id_is_resolved_before_config_name_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "settings.json").write_text(json.dumps({"providerInstances": {
                "antigravity_2": {"driver": "antigravity", "enabled": True, "displayName": "Work"}
            }}))
            cfg = root / "profiles.json"
            cfg.write_text('{"profiles":[{"name":"Work","token_file":"token"}]}')
            self.assertEqual(resolve_targets(
                profile_filter="antigravity_2", config_path=cfg, t3_userdata=root
            )[0].source, "t3")
            self.assertEqual(resolve_targets(
                profile_filter="Work", config_path=cfg, t3_userdata=root
            )[0].source, "config")

    @unittest.skipIf(os.name == "nt", "POSIX symlink test")
    def test_t3_checks_directory_components_at_staging(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "settings.json").write_text(json.dumps({"providerInstances": {
                "antigravity": {"driver": "antigravity", "enabled": True}
            }}))
            instance = root / "providers" / "antigravity" / hashlib.sha256(b"antigravity").hexdigest()
            token = instance / "antigravity-acp" / "antigravity-oauth-token"
            token.parent.mkdir(parents=True)
            token.write_text('{"id_token_email":"one@example.invalid"}')
            profile, = discover_t3_profiles(root)
            redirected = instance.rename(root / "redirected")
            instance.symlink_to(redirected, target_is_directory=True)
            with self.assertRaises(OSError):
                with staged_profile_env(profile.token_path, trusted_root=profile.trusted_root):
                    self.fail("Should not stage credentials through an instance symlink")
            target, = resolve_targets(config_path=root / "missing.json", t3_userdata=root)
            self.assertEqual(target.source, "t3")

    def test_explicit_profile_finds_unready_t3_instance(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            t3_dir = root / "t3"
            t3_dir.mkdir()
            (t3_dir / "settings.json").write_text(json.dumps({
                "providerInstances": {
                    "antigravity": {"driver": "antigravity", "displayName": "alpha", "enabled": True},
                }
            }))
            # Default run falls back to system because no T3 token exists yet.
            default_targets = resolve_targets(config_path=root / "none.json", t3_userdata=t3_dir)
            self.assertEqual(default_targets[0].source, "system")

            # Explicit -P alpha still finds the unready T3 instance so it reports missing_token.
            explicit = resolve_targets(
                profile_filter="alpha",
                config_path=root / "none.json",
                t3_userdata=t3_dir,
            )
            self.assertEqual(len(explicit), 1)
            self.assertEqual(explicit[0].source, "t3")
            self.assertTrue(explicit[0].missing_token)

    def test_ambiguous_config_profiles_raise_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tok = root / "tok"
            tok.write_text('{"id_token_email":"u@example.invalid"}')
            cfg = root / "profiles.json"
            cfg.write_text(json.dumps({
                "profiles": [
                    {"name": "dup", "token_file": str(tok)},
                    {"name": "DUP", "token_file": str(tok)},
                ]
            }))
            with self.assertRaisesRegex(ValueError, "multiple accounts"):
                resolve_targets(profile_filter="dup", config_path=cfg, t3_userdata=root / "no-t3")

    def test_sanitize_label_strips_ansi_and_controls(self):
        self.assertEqual(sanitize_label("\x1b[31mwork\x1b[0m\n\tname"), "work name")
        self.assertIsNone(sanitize_label("\x1b[2J\r\n"))

    def test_staged_profile_env_prefers_profile_local_onboarding_and_enforces_perms(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile_dir = root / "acp"
            (profile_dir / "cache").mkdir(parents=True)
            src_tok = profile_dir / "antigravity-oauth-token"
            src_tok.write_text('{"id_token_email":"u@example.invalid"}')
            (profile_dir / "cache" / "onboarding.json").write_text(json.dumps({
                "consumerOnboardingComplete": True,
                "onboardingComplete": True,
                "ignoredSecret": "should-not-copy",
            }))

            meta: dict[str, str | None] = {}
            with staged_profile_env(src_tok, metadata=meta) as (env, workspace):
                staged_home = Path(env["HOME"])
                staged_gemini = Path(env["GEMINI_HOME"])
                staged_cli = staged_gemini / "antigravity-cli"
                staged_tok = staged_cli / "antigravity-oauth-token"
                staged_ob = staged_cli / "cache" / "onboarding.json"
                self.assertTrue(workspace.is_dir())
                self.assertEqual(meta["account_hint"], "u@example.invalid")
                self.assertEqual(env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"], "1")
                self.assertEqual(staged_tok.read_text(), src_tok.read_text())
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(staged_home.stat().st_mode), 0o700)
                    self.assertEqual(stat.S_IMODE(staged_gemini.stat().st_mode), 0o700)
                    self.assertEqual(stat.S_IMODE(staged_cli.stat().st_mode), 0o700)
                    self.assertEqual(stat.S_IMODE(staged_tok.stat().st_mode), 0o600)
                ob_data = json.loads(staged_ob.read_text())
                self.assertTrue(ob_data["onboardingComplete"])
                self.assertNotIn("ignoredSecret", ob_data)

            self.assertFalse(staged_home.exists())


class CliMultiAccountAndI18nTest(unittest.TestCase):
    @staticmethod
    def _sample_usage(account: str | None) -> Usage:
        return Usage(
            account=account,
            groups=[
                Group(
                    name="Gemini Models",
                    description="Gemini 4",
                    buckets=[
                        Window(name="5h", window="5h", remaining_fraction=0.8, reset_time="2026-12-01T15:00:00Z"),
                        Window(name="weekly", window="weekly", remaining_fraction=0.9, reset_time="2026-12-07T15:00:00Z"),
                    ],
                )
            ],
        )

    def test_profile_and_system_are_mutually_exclusive_and_blank_profile_rejected(self):
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
            main(["-P", "work", "--system"])
        self.assertEqual(ctx.exception.code, 2)

        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
            main(["-P", "   ", "--lang", "zh"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("不能为空", err.getvalue())

    def test_multi_account_preserves_order_when_workers_finish_out_of_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tok1 = root / "t1"
            tok2 = root / "t2"
            tok1.write_text(json.dumps({"id_token_email": "first@example.invalid"}))
            tok2.write_text(json.dumps({"id_token_email": "second@example.invalid"}))
            p1 = Profile(name="first", source="config", token_path=tok1, account_hint="first@example.invalid")
            p2 = Profile(name="second", source="config", token_path=tok2, account_hint="second@example.invalid")

            def fake_query(executable, workspace, env, **kwargs):
                staged = Path(env["GEMINI_HOME"]) / "antigravity-cli" / "antigravity-oauth-token"
                email = json.loads(staged.read_text())["id_token_email"]
                # Make the first profile finish noticeably slower than the second.
                if email == "first@example.invalid":
                    time.sleep(0.15)
                    return self._sample_usage(email), Credits(10)
                return self._sample_usage(email), Credits(20)

            out = io.StringIO()
            with patch("agq.cli.find_agy", return_value="/usr/bin/agy"), \
                 patch("agq.cli.resolve_targets", return_value=[p1, p2]), \
                 patch("agq.cli.query", side_effect=fake_query), \
                 redirect_stdout(out):
                code = main(["--json", "--lang", "en"])

        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual([a["name"] for a in payload["accounts"]], ["first", "second"])
        self.assertEqual(
            [a["usage"]["account"] for a in payload["accounts"]],
            ["first@example.invalid", "second@example.invalid"],
        )

    def test_multi_account_isolates_unexpected_error_and_hides_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tok_good = root / "tok-good"
            tok_bug = root / "tok-bug"
            tok_good.write_text(json.dumps({"id_token_email": "good@example.invalid"}))
            tok_bug.write_text(json.dumps({"id_token_email": "bug@example.invalid"}))
            p1 = Profile(name="good", source="config", token_path=tok_good, account_hint="good@example.invalid")
            p2 = Profile(name="broken-io", source="config", token_path=Path("/secret/user/path/tok"))
            p3 = Profile(name="broken-bug", source="config", token_path=tok_bug, account_hint="bug@example.invalid")

            def fake_query(executable, workspace, env, **kwargs):
                staged = Path(env["GEMINI_HOME"]) / "antigravity-cli" / "antigravity-oauth-token"
                email = json.loads(staged.read_text())["id_token_email"]
                if email == "bug@example.invalid":
                    raise RuntimeError("unexpected")
                return self._sample_usage(email), Credits(5)

            out = io.StringIO()
            with patch("agq.cli.find_agy", return_value="/usr/bin/agy"), \
                 patch("agq.cli.resolve_targets", return_value=[p1, p2, p3]), \
                 patch("agq.cli.query", side_effect=fake_query), \
                 redirect_stdout(out):
                code = main(["--json", "--lang", "zh"])

        self.assertEqual(code, 1)
        raw = out.getvalue()
        # JSON must be ASCII-escaped so CP1252/CP936 pipes never raise UnicodeEncodeError.
        raw.encode("ascii")
        self.assertNotIn("/secret/user/path", raw)
        payload = json.loads(raw)
        statuses = {a["name"]: a for a in payload["accounts"]}
        self.assertEqual(statuses["good"]["status"], "ok")
        self.assertEqual(statuses["good"]["usage"]["account"], "good@example.invalid")
        self.assertEqual(statuses["broken-io"]["error_code"], "staging_io")
        self.assertEqual(statuses["broken-bug"]["error_code"], "unexpected_error")

    def test_multi_account_chinese_dashboard_sanitizes_control_chars(self):
        p1 = Profile(name="\x1b[31macct1\x1b[0m", source="t3", token_path=None, account_hint="a@example.invalid")
        p2 = Profile(name="acct2", source="t3", token_path=None, missing_token=True)

        out = io.StringIO()
        err = io.StringIO()
        with patch("agq.cli.find_agy", return_value="/usr/bin/agy"), \
             patch("agq.cli.resolve_targets", return_value=[p1, p2]), \
             patch("agq.cli.query", return_value=(self._sample_usage(None), Credits(None, "Not enabled"))), \
             patch.dict(os.environ, {"NO_COLOR": "1"}), \
             redirect_stdout(out), redirect_stderr(err):
            code = main(["--lang", "zh"])

        rendered = out.getvalue()
        self.assertEqual(code, 1)
        self.assertNotIn("\x1b[31m", rendered)
        self.assertIn("多账号总览", rendered)
        self.assertIn("acct1", rendered)
        self.assertIn("AI Credits 余额  未启用", rendered)
        self.assertIn("尚未生成独立登录凭证", rendered)

    def test_watch_json_emits_error_object_on_single_account_failure(self):
        from agq.agy import QueryError

        p1 = Profile(name=None, source="system")
        out = io.StringIO()
        err = io.StringIO()
        with patch("agq.cli.find_agy", return_value="/usr/bin/agy"), \
             patch("agq.cli.resolve_targets", return_value=[p1]), \
             patch("agq.cli.query", side_effect=QueryError("network down")), \
             patch("agq.cli._TerminationState.wait", side_effect=KeyboardInterrupt), \
             redirect_stdout(out), redirect_stderr(err):
            code = main(["--watch", "60", "--json", "--lang", "en"])

        self.assertEqual(code, 0)
        line = json.loads(out.getvalue().strip())
        self.assertIsNone(line["usage"])
        self.assertEqual(line["error"], "network down")
        self.assertEqual(line["error_code"], "query_error")

    def test_watch_does_not_switch_accounts_and_recovers_when_settings_return(self):
        profile = Profile(name="work", source="config")
        out = io.StringIO()
        with patch("agq.cli.find_agy", return_value="agy"), \
             patch("agq.cli.resolve_targets", side_effect=[
                 [profile], ValueError("bad settings"), [Profile(name=None, source="system")], [profile],
             ]), \
             patch("agq.cli.query", return_value=(self._sample_usage("work@example.invalid"), None)) as query, \
             patch("agq.cli._TerminationState.wait", side_effect=[False, False, False, True]), \
             redirect_stdout(out):
            self.assertEqual(main(["--watch", "--json", "--lang", "en"]), 0)
        first, invalid, changed, recovered = map(json.loads, out.getvalue().splitlines())
        self.assertEqual(first, recovered)
        self.assertEqual(invalid["error"], "bad settings")
        self.assertEqual(changed["error_code"], "profile_config")
        self.assertEqual(query.call_count, 2)

    def test_unknown_profile_returns_localized_error(self):
        err = io.StringIO()
        with patch("agq.cli.find_agy", return_value="/usr/bin/agy"), \
             patch("agq.profiles.discover_profiles", return_value=[]), \
             redirect_stderr(err):
            code = main(["-P", "ghost", "--lang", "zh"])
        self.assertEqual(code, 1)
        self.assertIn("未找到名为 'ghost'", err.getvalue())

    @unittest.skipUnless(sys.platform in ("darwin", "linux"), "POSIX multi-account subprocess test")
    def test_real_fake_agy_multi_account_staging_and_sigterm_cancellation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tok_a = root / "tok-a"
            tok_b = root / "tok-b"
            tok_a.write_text(json.dumps({"id_token_email": "alpha@example.invalid"}))
            tok_b.write_text(json.dumps({"id_token_email": "beta@example.invalid"}))
            cfg = root / "profiles.json"
            cfg.write_text(json.dumps({
                "profiles": [
                    {"name": "alpha", "token_file": str(tok_a)},
                    {"name": "beta", "token_file": str(tok_b)},
                ]
            }))

            fake_agy = root / "agy"
            fake_agy.write_text(textwrap.dedent(f"""\
                #!{sys.executable}
                import json, os, sys
                from pathlib import Path
                tok_file = Path(os.environ["GEMINI_HOME"]) / "antigravity-cli" / "antigravity-oauth-token"
                email = json.loads(tok_file.read_text())["id_token_email"]
                cmd = sys.argv[sys.argv.index("-p") + 1]
                if cmd == "/usage":
                    print(json.dumps({{
                        "status": "OK",
                        "num_turns": 0,
                        "account": email,
                        "command": {{
                            "name": "/usage",
                            "data": {{
                                "groups": [{{
                                    "name": "Gemini",
                                    "buckets": [{{"window": "5h", "remaining_fraction": 0.75}}],
                                }}]
                            }},
                        }},
                    }}))
                else:
                    print(json.dumps({{"status": "OK", "num_turns": 0, "command": {{"name": "/credits", "data": {{"remaining_credits": 42}}}}}}))
            """))
            fake_agy.chmod(0o700)

            env = {
                **os.environ,
                "PATH": f"{root}{os.pathsep}{os.environ.get('PATH', '')}",
                "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
                "AGQ_CONFIG": str(cfg),
                "AGQ_NO_T3": "1",
            }
            proc = subprocess.run(
                [sys.executable, "-c", "from agq.cli import main; raise SystemExit(main())", "--print-mode", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            accounts = {a["name"]: a for a in data["accounts"]}
            self.assertEqual(accounts["alpha"]["usage"]["account"], "alpha@example.invalid")
            self.assertEqual(accounts["beta"]["usage"]["account"], "beta@example.invalid")
            self.assertEqual(accounts["alpha"]["credits"]["remaining_credits"], 42)

            # Now test SIGTERM during multi-account run: must exit 143 promptly, kill children,
            # and never launch /credits after cancellation.
            credits_marker = root / "credits-ran"
            pids_dir = root / "pids"
            pids_dir.mkdir()
            slow_agy = root / "agy"
            slow_agy.write_text(textwrap.dedent(f"""\
                #!{sys.executable}
                import os, sys, time
                from pathlib import Path
                cmd = sys.argv[sys.argv.index("-p") + 1]
                if cmd == "/credits":
                    Path({str(credits_marker)!r}).write_text("ran")
                (Path({str(pids_dir)!r}) / str(os.getpid())).write_text("1")
                time.sleep(30)
            """))
            slow_agy.chmod(0o700)

            with subprocess.Popen(
                [sys.executable, "-c", "from agq.cli import main; raise SystemExit(main())", "--print-mode"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            ) as p:
                deadline = time.monotonic() + 5
                while len(list(pids_dir.iterdir())) < 2 and time.monotonic() < deadline:
                    time.sleep(0.02)
                child_pids = [int(f.name) for f in pids_dir.iterdir()]
                p.send_signal(signal.SIGTERM)
                rc = p.wait(timeout=5)
            self.assertEqual(len(child_pids), 2, "Both workers must start before SIGTERM")
            self.assertEqual(rc, 128 + signal.SIGTERM)
            time.sleep(0.1)
            for pid in child_pids:
                self.assertFalse(_pid_alive(pid), f"Orphan child {pid} still alive after SIGTERM")
            self.assertFalse(credits_marker.exists(), "/credits must not launch after SIGTERM")


if __name__ == "__main__":
    unittest.main()
