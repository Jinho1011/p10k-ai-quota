import email.message
import importlib.machinery
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
BIN_PATH = REPO_ROOT / "bin" / "ai-quota-refresh"
GITIGNORE_PATH = REPO_ROOT / ".gitignore"
INSTALL_SH_PATH = REPO_ROOT / "install.sh"
SYSTEMD_SERVICE_PATH = REPO_ROOT / "systemd" / "ai-quota-refresh.service"
ZSH_PATH = REPO_ROOT / "zsh" / "p10k-ai-quota.zsh"

TEST_WEBHOOK_URL = "https://orca.example.invalid/webhooks/secret-token-xyz123"


def load_refresher_module():
    loader = importlib.machinery.SourceFileLoader("ai_quota_refresh", str(BIN_PATH))
    spec = importlib.util.spec_from_loader("ai_quota_refresh", loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules["ai_quota_refresh"] = module
    loader.exec_module(module)
    return module


aiq = load_refresher_module()


class _FakeHTTPResponse:
    def __init__(self, status=200):
        self.status = status

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class AiQuotaWebhookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache_dir = Path(self.tmp.name)
        self.state_file = str(self.cache_dir / "ai-quota.state.json")
        self.prompt_file = str(self.cache_dir / "ai-quota-prompt.zsh")
        self.webhook_state_file = str(self.cache_dir / "ai-quota-webhook.state.json")

        self.patchers = [
            mock.patch.object(aiq, "STATE_FILE", self.state_file),
            mock.patch.object(aiq, "PROMPT_FILE", self.prompt_file),
            mock.patch.object(aiq, "WEBHOOK_STATE_FILE", self.webhook_state_file),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self):
        for p in reversed(self.patchers):
            p.stop()
        self.tmp.cleanup()

    def _run_main(self, data, agy_data=None, agy_present=True, now=1_800_000_000, env=None):
        agy_proc = mock.MagicMock() if agy_present else None
        fake_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("AI_QUOTA_ORCA_WEBHOOK_URL", "AI_QUOTA_WEBHOOK_COOLDOWN", "AI_QUOTA_WEBHOOK_TIMEOUT")
        }
        if env:
            fake_env.update(env)

        stderr_buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, fake_env, clear=True),
            mock.patch.object(aiq, "resolve_probe_cmd", return_value=["ai-usage"]),
            mock.patch.object(aiq, "probe", return_value=data),
            mock.patch.object(aiq, "start_agy", return_value=agy_proc),
            mock.patch.object(aiq, "finish_agy", return_value=(agy_data if agy_data is not None else {})),
            mock.patch.object(aiq.time, "time", return_value=float(now)),
            mock.patch("sys.stderr", stderr_buf),
        ):
            rc = aiq.main()
        return rc, stderr_buf.getvalue()

    def test_threshold_boundaries_and_reset_formatting(self):
        now = 1_800_000_000
        # 5h at 20% remaining (used=80), 7d at 15% remaining (used=85) -> both trigger
        # 5h at 21% remaining (used=79), 7d at 16% remaining (used=84) -> neither triggers
        data = {
            "codex": {
                "as_of": now - 10,
                "primary": {"window_minutes": 300, "used_percent": 79.0, "reset_at": now + 3600},
                "secondary": {"window_minutes": 10080, "used_percent": 85.0, "reset_in_seconds": 90000},
            },
            "claude": {
                "status": 200,
                "primary": {"window_minutes": 300, "used_percent": 80.0, "reset_at": now + 5400},
                "secondary": {"window_minutes": 10080, "used_percent": 84.0, "reset_at": now + 172800},
            },
        }
        agy_data = {
            "status": "SUCCESS",
            "command": {
                "data": {
                    "groups": [
                        {
                            "buckets": [
                                {
                                    "id": "gemini-5h",
                                    "remaining_fraction": 0.195,  # used=80.5 -> floor(19.5)=19%
                                    "reset_time": "2027-01-15T19:00:00Z",
                                },
                                {
                                    "id": "gemini-weekly",
                                    "remaining_fraction": 0.85,  # used=15 -> 85% remaining
                                    "reset_time": "1970-01-01T00:00:00Z",  # epoch 0 placeholder -> ignored
                                },
                            ]
                        }
                    ]
                }
            },
        }

        captured = []

        def fake_urlopen(req, timeout=None):
            captured.append((req, timeout))
            return _FakeHTTPResponse(200)

        with mock.patch.object(aiq.urllib.request, "urlopen", side_effect=fake_urlopen):
            rc, stderr = self._run_main(
                data,
                agy_data=agy_data,
                now=now,
                env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
            )

        self.assertEqual(rc, 0)
        self.assertIn("ok ", stderr)
        self.assertEqual(len(captured), 1)
        req, timeout = captured[0]
        self.assertEqual(req.full_url, TEST_WEBHOOK_URL)
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("Content-type"), "application/json; charset=utf-8")
        self.assertEqual(timeout, aiq.WEBHOOK_DEFAULT_TIMEOUT)

        payload = json.loads(req.data.decode("utf-8"))
        self.assertEqual(payload["event"], "ai_quota_alert")
        self.assertEqual(payload["source"], "p10k-ai-quota")
        self.assertEqual(payload["timestamp"], now)
        self.assertTrue(payload["timestamp_iso"].endswith("Z"))

        trigger_pairs = {(t["provider"], t["condition"]) for t in payload["triggers"]}
        self.assertEqual(
            trigger_pairs,
            {
                ("codex", "low_7d"),
                ("claude", "low_5h"),
                ("gemini", "low_5h"),
            },
        )
        for trig in payload["triggers"]:
            self.assertNotIn("key", trig)

        providers = payload["providers"]
        self.assertEqual(providers["codex"]["5h"]["remaining_percent"], 21)
        self.assertEqual(providers["codex"]["5h"]["reset_in_seconds"], 3600)
        self.assertEqual(providers["codex"]["5h"]["reset_in"], "1h00m")
        self.assertEqual(providers["codex"]["7d"]["remaining_percent"], 15)
        self.assertEqual(providers["codex"]["7d"]["reset_in_seconds"], 90000)
        self.assertEqual(providers["codex"]["7d"]["reset_in"], "1d01h")
        self.assertIsNone(providers["codex"]["error"])

        self.assertEqual(providers["claude"]["5h"]["remaining_percent"], 20)
        self.assertEqual(providers["claude"]["5h"]["reset_in"], "1h30m")
        self.assertEqual(providers["claude"]["7d"]["remaining_percent"], 16)

        self.assertEqual(providers["gemini"]["5h"]["remaining_percent"], 19)
        self.assertIsNotNone(providers["gemini"]["5h"]["reset_at"])
        self.assertEqual(providers["gemini"]["7d"]["remaining_percent"], 85)
        self.assertIsNone(providers["gemini"]["7d"]["reset_at"])
        self.assertIsNone(providers["gemini"]["7d"]["reset_in"])

    def test_stale_cached_values_do_not_trigger_threshold_alerts(self):
        now = 1_800_000_000
        # Seed stale low values into STATE_FILE
        with open(self.state_file, "w", encoding="utf-8") as fh:
            json.dump({"cl_5h": {"used": 95.0, "at": now - 3600}}, fh)

        # Fresh probe fails for claude (no error field -> just empty) and codex is healthy
        data = {
            "codex": {
                "as_of": now,
                "primary": {"window_minutes": 300, "used_percent": 10.0},
                "secondary": {"window_minutes": 10080, "used_percent": 10.0},
            },
            "claude": {},
        }

        with mock.patch.object(aiq.urllib.request, "urlopen") as mocked_open:
            rc, _ = self._run_main(
                data,
                agy_present=False,
                now=now,
                env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
            )
        self.assertEqual(rc, 0)
        mocked_open.assert_not_called()

        # Verify build_webhook_payload marks stale metrics accurately
        state = aiq.load_state()
        payload = aiq.build_webhook_payload(
            state,
            {"codex": None, "claude": None, "gemini": None},
            [{"key": "codex:low_5h", "provider": "codex", "condition": "low_5h", "reason": "test"}],
            now,
        )
        self.assertTrue(payload["providers"]["claude"]["5h"]["stale"])
        self.assertEqual(payload["providers"]["claude"]["5h"]["remaining_percent"], 5)

    def test_auth_expired_and_error_triggers(self):
        now = 1_800_000_000
        cases = [
            (
                "claude_auth_expired_no_refresh",
                {"claude": {"error": "auth-expired-no-refresh"}},
                {},
                False,
                "claude",
                "auth_expired",
                "auth-expired-no-refresh",
            ),
            (
                "claude_env_token_expired",
                {"claude": {"error": "env-token-expired"}},
                {},
                False,
                "claude",
                "auth_expired",
                "env-token-expired",
            ),
            (
                "claude_http_401",
                {"claude": {"status": 401}},
                {},
                False,
                "claude",
                "auth_expired",
                "http-401",
            ),
            (
                "codex_fresh_probe_auth_error_even_with_stale_sqlite",
                {
                    "codex": {
                        "as_of": now - 30,
                        "_source": "sqlite-snapshot",
                        "_fresh_probe_error": "auth-expired",
                        "secondary": {"window_minutes": 10080, "used_percent": 10.0},
                    }
                },
                {},
                False,
                "codex",
                "auth_expired",
                "auth-expired",
            ),
            (
                "gemini_agy_error_status",
                {},
                {"status": "ERROR", "message": "auth expired: please login"},
                True,
                "gemini",
                "auth_expired",
                "auth expired: please login",
            ),
            (
                "gemini_agy_timeout",
                {},
                {"error": "agy-timeout"},
                True,
                "gemini",
                "error",
                "agy-timeout",
            ),
        ]

        for name, data, agy_data, agy_present, exp_prov, exp_cond, exp_err in cases:
            with self.subTest(case=name):
                if os.path.exists(self.webhook_state_file):
                    os.unlink(self.webhook_state_file)
                if os.path.exists(self.state_file):
                    os.unlink(self.state_file)

                sent = []

                def fake_urlopen(req, timeout=None):
                    sent.append(json.loads(req.data.decode("utf-8")))
                    return _FakeHTTPResponse(200)

                with (
                    mock.patch.object(aiq.urllib.request, "urlopen", side_effect=fake_urlopen),
                    mock.patch.object(aiq.shutil, "which", return_value=None),
                ):
                    rc, _ = self._run_main(
                        data,
                        agy_data=agy_data,
                        agy_present=agy_present,
                        now=now,
                        env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
                    )
                self.assertEqual(rc, 0)
                self.assertEqual(len(sent), 1)
                payload = sent[0]
                self.assertEqual(payload["providers"][exp_prov]["error"], exp_err)
                self.assertEqual(payload["providers"][exp_prov]["error_kind"], exp_cond)
                self.assertTrue(
                    any(t["provider"] == exp_prov and t["condition"] == exp_cond for t in payload["triggers"])
                )

    def test_missing_optional_clis_do_not_trigger_false_alerts(self):
        now = 1_800_000_000
        data = {
            "codex": {"error": "codex-not-in-path"},
            "claude": {"error": "no-token-found"},
        }
        with (
            mock.patch.object(aiq.urllib.request, "urlopen") as mocked_open,
            mock.patch.object(aiq.shutil, "which", return_value=None),
        ):
            rc, _ = self._run_main(
                data,
                agy_present=False,
                now=now,
                env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
            )
        self.assertEqual(rc, 0)
        mocked_open.assert_not_called()

    def test_cooldown_per_provider_and_condition(self):
        t0 = 1_800_000_000
        low_claude_5h = {
            "claude": {
                "status": 200,
                "primary": {"window_minutes": 300, "used_percent": 85.0, "reset_at": t0 + 3000},
                "secondary": {"window_minutes": 10080, "used_percent": 10.0, "reset_at": t0 + 100000},
            }
        }

        sent_payloads = []

        def fake_urlopen(req, timeout=None):
            sent_payloads.append(json.loads(req.data.decode("utf-8")))
            return _FakeHTTPResponse(204)

        with mock.patch.object(aiq.urllib.request, "urlopen", side_effect=fake_urlopen):
            # 1) Initial trigger sends 1 POST and persists state with 0600 perms
            self._run_main(
                low_claude_5h,
                agy_present=False,
                now=t0,
                env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
            )
            self.assertEqual(len(sent_payloads), 1)
            self.assertTrue(os.path.exists(self.webhook_state_file))
            self.assertEqual(stat.S_IMODE(os.stat(self.webhook_state_file).st_mode), 0o600)

            # 2) Same condition 1h later (< 2h default) -> suppressed
            self._run_main(
                low_claude_5h,
                agy_present=False,
                now=t0 + 3600,
                env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
            )
            self.assertEqual(len(sent_payloads), 1)

            # 3) Different condition on same provider (low_7d) + different provider (gemini low_5h) -> fires for active only
            low_both_7d_and_gemini = {
                "claude": {
                    "status": 200,
                    "primary": {"window_minutes": 300, "used_percent": 85.0},
                    "secondary": {"window_minutes": 10080, "used_percent": 90.0},
                }
            }
            agy_low = {
                "status": "SUCCESS",
                "command": {
                    "data": {
                        "groups": [
                            {
                                "buckets": [
                                    {"id": "gemini-5h", "remaining_fraction": 0.10},
                                    {"id": "gemini-weekly", "remaining_fraction": 0.90},
                                ]
                            }
                        ]
                    }
                },
            }
            self._run_main(
                low_both_7d_and_gemini,
                agy_data=agy_low,
                agy_present=True,
                now=t0 + 3660,
                env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
            )
            self.assertEqual(len(sent_payloads), 2)
            active_keys = {(t["provider"], t["condition"]) for t in sent_payloads[1]["triggers"]}
            self.assertEqual(active_keys, {("claude", "low_7d"), ("gemini", "low_5h")})

            # Prior cooldown timestamp for claude:low_5h must still be t0
            saved = aiq.load_webhook_state(self.webhook_state_file)
            self.assertEqual(saved["cooldowns"]["claude:low_5h"], t0)
            self.assertEqual(saved["cooldowns"]["claude:low_7d"], t0 + 3660)

            # 4) After 7200s from t0, claude:low_5h fires again
            self._run_main(
                low_claude_5h,
                agy_present=False,
                now=t0 + 7200,
                env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
            )
            self.assertEqual(len(sent_payloads), 3)
            self.assertEqual(
                [(t["provider"], t["condition"]) for t in sent_payloads[2]["triggers"]],
                [("claude", "low_5h")],
            )

            # 5) Custom cooldown env var respected; invalid value falls back to 7200
            self._run_main(
                low_claude_5h,
                agy_present=False,
                now=t0 + 7230,
                env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL, "AI_QUOTA_WEBHOOK_COOLDOWN": "30"},
            )
            self.assertEqual(len(sent_payloads), 4)

            self._run_main(
                low_claude_5h,
                agy_present=False,
                now=t0 + 7300,
                env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL, "AI_QUOTA_WEBHOOK_COOLDOWN": "not-an-int"},
            )
            self.assertEqual(len(sent_payloads), 4)

    def test_corrupt_webhook_state_file_recovers(self):
        with open(self.webhook_state_file, "w", encoding="utf-8") as fh:
            fh.write("{corrupt-json")
        loaded = aiq.load_webhook_state(self.webhook_state_file)
        self.assertEqual(loaded, {"cooldowns": {}})

        with open(self.webhook_state_file, "w", encoding="utf-8") as fh:
            json.dump({"cooldowns": {"bad_bool": True, "ok": 1234}}, fh)
        loaded2 = aiq.load_webhook_state(self.webhook_state_file)
        self.assertEqual(loaded2, {"cooldowns": {"ok": 1234}})

    def test_unset_or_invalid_url_fails_safe_without_network_or_state(self):
        now = 1_800_000_000
        alert_data = {"claude": {"error": "auth-expired-no-refresh"}}
        for bad_url in (None, "", "   ", "ftp://orca.example.invalid/hook", "not-a-url"):
            with self.subTest(url=bad_url):
                if os.path.exists(self.webhook_state_file):
                    os.unlink(self.webhook_state_file)
                env = {"AI_QUOTA_ORCA_WEBHOOK_URL": bad_url} if bad_url is not None else {}
                with mock.patch.object(aiq.urllib.request, "urlopen") as mocked_open:
                    rc, _ = self._run_main(alert_data, agy_present=False, now=now, env=env)
                self.assertEqual(rc, 0)
                mocked_open.assert_not_called()
                self.assertFalse(os.path.exists(self.webhook_state_file))
                self.assertTrue(os.path.exists(self.state_file))
                self.assertTrue(os.path.exists(self.prompt_file))

    def test_http_failures_are_failsafe_skip_cooldown_and_never_leak_url(self):
        now = 1_800_000_000
        alert_data = {
            "claude": {
                "status": 200,
                "primary": {"window_minutes": 300, "used_percent": 95.0},
                "secondary": {"window_minutes": 10080, "used_percent": 10.0},
            }
        }
        http_err = urllib.error.HTTPError(
            TEST_WEBHOOK_URL, 500, "Internal Server Error", email.message.Message(), io.BytesIO(b"fail")
        )
        failures = [
            urllib.error.URLError("connection refused"),
            http_err,
            TimeoutError("timed out"),
        ]
        for exc in failures:
            with self.subTest(exc=type(exc).__name__):
                if os.path.exists(self.webhook_state_file):
                    os.unlink(self.webhook_state_file)
                with mock.patch.object(aiq.urllib.request, "urlopen", side_effect=exc):
                    rc, stderr = self._run_main(
                        alert_data,
                        agy_present=False,
                        now=now,
                        env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
                    )
                self.assertEqual(rc, 0)
                self.assertIn("webhook-failed:", stderr)
                self.assertNotIn("secret-token-xyz123", stderr)
                self.assertNotIn(TEST_WEBHOOK_URL, stderr)
                self.assertFalse(os.path.exists(self.webhook_state_file))
                self.assertTrue(os.path.exists(self.state_file))
                self.assertTrue(os.path.exists(self.prompt_file))

    def test_finish_agy_timeout_and_bad_json(self):
        fake_proc = mock.MagicMock()
        fake_proc.communicate.side_effect = [
            subprocess.TimeoutExpired(cmd=["agy"], timeout=1),
            (b"", b""),
        ]
        with mock.patch("sys.stderr", io.StringIO()):
            res = aiq.finish_agy(fake_proc, aiq.time.monotonic() + 1)
        self.assertEqual(res, {"error": "agy-timeout"})
        fake_proc.kill.assert_called_once()

        bad_proc = mock.MagicMock()
        bad_proc.communicate.return_value = (b"not json", b"auth expired")
        with mock.patch("sys.stderr", io.StringIO()):
            res2 = aiq.finish_agy(bad_proc, aiq.time.monotonic() + 1)
        self.assertEqual(res2, {"error": "auth expired"})

    def test_repo_hygiene_systemd_and_zsh_prompt_untouched(self):
        service_text = SYSTEMD_SERVICE_PATH.read_text(encoding="utf-8")
        repo_env_line = "EnvironmentFile=-__REPO_DIR__/.env"
        user_env_line = "EnvironmentFile=-%h/.config/p10k-ai-quota/webhook.env"
        self.assertIn(repo_env_line, service_text)
        self.assertIn(user_env_line, service_text)
        self.assertLess(service_text.index(repo_env_line), service_text.index(user_env_line))
        self.assertNotIn("/home/", service_text)

        gitignore_lines = [line.strip() for line in GITIGNORE_PATH.read_text(encoding="utf-8").splitlines()]
        self.assertIn(".env", gitignore_lines)

        zsh_code_lines = [
            line.lower()
            for line in ZSH_PATH.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        zsh_code = "\n".join(zsh_code_lines)
        self.assertNotIn("webhook", zsh_code)
        self.assertNotIn("curl", zsh_code)
        self.assertNotIn("http", zsh_code)
        self.assertNotIn("python", zsh_code)

    @unittest.skipUnless(sys.platform == "linux", "systemd install test is Linux-only")
    def test_install_sh_renders_repo_dotenv_in_systemd_unit(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            xdg_config = root / "config"
            xdg_cache = root / "cache"
            stub_bin = root / "stub_bin"
            systemctl_log = root / "systemctl.log"
            for d in (home, xdg_config, xdg_cache, stub_bin):
                d.mkdir(parents=True, exist_ok=True)

            stubs = {
                "zsh": "#!/bin/sh\nexit 0\n",
                "loginctl": "#!/bin/sh\necho yes\nexit 0\n",
                "ai-usage": "#!/bin/sh\necho '{}'\nexit 0\n",
                "agy": "#!/bin/sh\necho '{}'\nexit 0\n",
                "systemctl": f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{systemctl_log}"\nexit 0\n',
            }
            for name, body in stubs.items():
                p = stub_bin / name
                p.write_text(body, encoding="utf-8")
                p.chmod(0o755)

            env = {
                "HOME": str(home),
                "XDG_CONFIG_HOME": str(xdg_config),
                "XDG_CACHE_HOME": str(xdg_cache),
                "PATH": f"{stub_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            }
            res = subprocess.run(
                ["bash", str(INSTALL_SH_PATH)],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
            )
            self.assertEqual(res.returncode, 0, msg=f"stdout={res.stdout}\nstderr={res.stderr}")

            unit_path = xdg_config / "systemd" / "user" / "ai-quota-refresh.service"
            self.assertTrue(unit_path.is_file())
            self.assertEqual(stat.S_IMODE(unit_path.stat().st_mode), 0o644)

            unit_text = unit_path.read_text(encoding="utf-8")
            repo_env_line = f"EnvironmentFile=-{REPO_ROOT}/.env"
            user_env_line = "EnvironmentFile=-%h/.config/p10k-ai-quota/webhook.env"
            self.assertIn(repo_env_line, unit_text)
            self.assertIn(user_env_line, unit_text)
            self.assertLess(unit_text.index(repo_env_line), unit_text.index(user_env_line))
            self.assertNotIn("__REPO_DIR__", unit_text)

            sc_log = systemctl_log.read_text(encoding="utf-8")
            self.assertIn("--user daemon-reload", sc_log)
            self.assertIn("--user enable --now ai-quota-refresh.timer", sc_log)


if __name__ == "__main__":
    unittest.main()
