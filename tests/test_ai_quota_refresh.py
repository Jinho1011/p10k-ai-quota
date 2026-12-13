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
            if k
            not in (
                "AI_QUOTA_ORCA_WEBHOOK_URL",
                "AI_QUOTA_WEBHOOK_TIMEOUT",
                "AI_QUOTA_WEBHOOK_ERROR_COOLDOWN",
                "AI_QUOTA_WEBHOOK_ERROR_THRESHOLD",
            )
        }
        fake_env["CLAUDE_CONFIG_DIR"] = str(self.cache_dir)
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

    def test_claude_idle_expiry_requires_usable_refresh_credentials(self):
        now = 1_800_000_000
        path = self.cache_dir / ".credentials.json"
        env = {"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL}
        error = {"error": "auth-expired-no-refresh"}
        token = {"refreshToken": "test-secret"}
        cases = [
            (token, error, False),
            ({**token, "refreshTokenExpiresAt": now * 1000 + 1}, error, False),
            ({**token, "refreshTokenExpiresAt": now * 1000}, error, True),
            ({**token, "refreshTokenExpiresAt": now * 1000 - 1}, error, True),
            ({**token, "refreshTokenExpiresAt": "tomorrow"}, error, True),
            ({**token, "refreshTokenExpiresAt": None}, error, True),
            ({}, error, True),
            ({"refreshToken": " "}, error, True),
            ({"refreshToken": True}, error, True),
            ([], error, True),
            (None, error, True),  # Corrupt JSON
            (token, {"error": "no-token-found"}, True),
            (token, {"error": "env-token-expired"}, True),
            (token, {"status": 401}, True),
            (token, {"status": 403}, True),
            (token, {**error, "status": 401}, True),
        ]
        for oauth, probe, should_alert in cases:
            with self.subTest(oauth=oauth, probe=probe):
                Path(self.webhook_state_file).unlink(missing_ok=True)
                contents = "{" if oauth is None else json.dumps({"claudeAiOauth": oauth})
                path.write_text(contents)
                with (
                    mock.patch.object(aiq.shutil, "which", return_value="/bin/claude"),
                    mock.patch.object(aiq.urllib.request, "urlopen", return_value=_FakeHTTPResponse(200)) as post,
                ):
                    rc, stderr = self._run_main({"claude": probe}, agy_present=False, now=now, env=env)
                self.assertEqual(rc, 0)
                self.assertEqual(post.call_count, int(should_alert))
                self.assertNotIn("test-secret", stderr)
                self.assertEqual(path.read_text(), contents)
                if should_alert:
                    body = post.call_args.args[0].data
                    self.assertNotIn(b"test-secret", body)
                    trigger = json.loads(body)["triggers"][0]
                    self.assertEqual((trigger["provider"], trigger["condition"]), ("claude", "auth_expired"))

    def test_idle_expiry_rearms_auth_alert_and_retains_stale_quota(self):
        now = 1_800_000_000
        env = {"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL}
        Path(self.state_file).write_text(json.dumps({"cl_5h": {"used": 95, "at": now - 3600}}))
        (self.cache_dir / ".credentials.json").write_text('{"claudeAiOauth":{"refreshToken":"test"}}')
        with mock.patch.object(aiq.urllib.request, "urlopen", return_value=_FakeHTTPResponse(200)) as post:
            self._run_main({"claude": {"status": 403}}, agy_present=False, now=now, env=env)
            self._run_main({"claude": {"error": "auth-expired-no-refresh"}}, agy_present=False, now=now + 300, env=env)
            self.assertEqual(post.call_count, 1)
            self.assertNotIn("claude:auth_expired", aiq.load_webhook_state(self.webhook_state_file)["alerts"])
            self.assertIn("5h 5%%?", Path(self.prompt_file).read_text())
            self._run_main({"claude": {"status": 401}}, agy_present=False, now=now + 600, env=env)
            self.assertEqual(post.call_count, 2)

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
                    if exp_cond == "error":
                        self.assertEqual(len(sent), 0)
                        saved = aiq.load_webhook_state(self.webhook_state_file)
                        self.assertEqual(saved["error_streaks"], {f"{exp_prov}:error": 1})
                        rc, _ = self._run_main(
                            data,
                            agy_data=agy_data,
                            agy_present=agy_present,
                            now=now + 300,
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

    def test_dedupe_same_reset_window_suppresses_after_hours(self):
        t0 = 1_800_000_000
        reset_5h = t0 + 18000
        reset_7d = t0 + 604800
        low_claude_5h = {
            "claude": {
                "status": 200,
                "primary": {"window_minutes": 300, "used_percent": 85.0, "reset_at": reset_5h},
                "secondary": {"window_minutes": 10080, "used_percent": 10.0, "reset_at": reset_7d},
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
            saved = aiq.load_webhook_state(self.webhook_state_file)
            self.assertEqual(
                saved["alerts"]["claude:low_5h"],
                {"sent_at": t0, "reset_at": reset_5h},
            )

            # 2) Same reset_at after 1h, 2h (former cooldown), and 4h -> still suppressed
            for dt in (3600, 7200, 14400):
                self._run_main(
                    low_claude_5h,
                    agy_present=False,
                    now=t0 + dt,
                    env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
                )
            self.assertEqual(len(sent_payloads), 1)

            # 3) +/-1s reset_at jitter within tolerance -> still suppressed
            jittered = {
                "claude": {
                    "status": 200,
                    "primary": {"window_minutes": 300, "used_percent": 86.0, "reset_at": reset_5h + 1},
                    "secondary": {"window_minutes": 10080, "used_percent": 10.0, "reset_at": reset_7d},
                }
            }
            self._run_main(
                jittered,
                agy_present=False,
                now=t0 + 14700,
                env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
            )
            self.assertEqual(len(sent_payloads), 1)

            # 4) Different condition on same provider (low_7d) + different provider (gemini low_5h) -> fires only those
            low_both_7d_and_gemini = {
                "claude": {
                    "status": 200,
                    "primary": {"window_minutes": 300, "used_percent": 85.0, "reset_at": reset_5h},
                    "secondary": {"window_minutes": 10080, "used_percent": 90.0, "reset_at": reset_7d},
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
                now=t0 + 15000,
                env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
            )
            self.assertEqual(len(sent_payloads), 2)
            active_keys = {(t["provider"], t["condition"]) for t in sent_payloads[1]["triggers"]}
            self.assertEqual(active_keys, {("claude", "low_7d"), ("gemini", "low_5h")})

            saved2 = aiq.load_webhook_state(self.webhook_state_file)
            self.assertEqual(saved2["alerts"]["claude:low_5h"], {"sent_at": t0, "reset_at": reset_5h})
            self.assertEqual(saved2["alerts"]["claude:low_7d"], {"sent_at": t0 + 15000, "reset_at": reset_7d})
            self.assertEqual(saved2["alerts"]["gemini:low_5h"], {"sent_at": t0 + 15000, "reset_at": None})

    def test_resends_on_new_reset_window_and_after_recovery(self):
        t0 = 1_800_000_000
        r1 = t0 + 200000
        r2 = r1 + 604800

        def codex_payload(used_percent, reset_at):
            return {
                "codex": {
                    "as_of": t0,  # Note: per-call `now` is passed when building test dicts below
                    "secondary": {"window_minutes": 10080, "used_percent": used_percent, "reset_at": reset_at},
                }
            }

        sent_payloads = []

        def fake_urlopen(req, timeout=None):
            sent_payloads.append(json.loads(req.data.decode("utf-8")))
            return _FakeHTTPResponse(200)

        with mock.patch.object(aiq.urllib.request, "urlopen", side_effect=fake_urlopen):
            # 1) Initial trigger in window R1
            p1 = codex_payload(90.0, r1)
            p1["codex"]["as_of"] = t0
            self._run_main(p1, agy_present=False, now=t0, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent_payloads), 1)

            # 2) Same R1 later -> suppressed
            p2 = codex_payload(92.0, r1)
            p2["codex"]["as_of"] = t0 + 10000
            self._run_main(p2, agy_present=False, now=t0 + 10000, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent_payloads), 1)

            # 3) Missing/stale probe does NOT clear alert state; subsequent R1 low stays suppressed
            self._run_main(
                {"codex": {}},
                agy_present=False,
                now=t0 + 10300,
                env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
            )
            saved_after_miss = aiq.load_webhook_state(self.webhook_state_file)
            self.assertIn("codex:low_7d", saved_after_miss["alerts"])

            p3 = codex_payload(93.0, r1)
            p3["codex"]["as_of"] = t0 + 10600
            self._run_main(p3, agy_present=False, now=t0 + 10600, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent_payloads), 1)

            # 4) New reset window R2 (still low without intermediate recovery) -> resends and updates reset_at
            p4 = codex_payload(88.0, r2)
            p4["codex"]["as_of"] = t0 + 605000
            self._run_main(p4, agy_present=False, now=t0 + 605000, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent_payloads), 2)
            self.assertEqual(
                aiq.load_webhook_state(self.webhook_state_file)["alerts"]["codex:low_7d"],
                {"sent_at": t0 + 605000, "reset_at": r2},
            )

            # 5) Same R2 -> suppressed
            p5 = codex_payload(89.0, r2)
            p5["codex"]["as_of"] = t0 + 620000
            self._run_main(p5, agy_present=False, now=t0 + 620000, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent_payloads), 2)

            # 6) Recovery above threshold (used=50 -> 50% > 15%) clears state without sending
            p6 = codex_payload(50.0, r2)
            p6["codex"]["as_of"] = t0 + 620300
            self._run_main(p6, agy_present=False, now=t0 + 620300, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent_payloads), 2)
            self.assertNotIn("codex:low_7d", aiq.load_webhook_state(self.webhook_state_file)["alerts"])

            # 7) Drops back below threshold within the same R2 -> resends
            p7 = codex_payload(86.0, r2)
            p7["codex"]["as_of"] = t0 + 620600
            self._run_main(p7, agy_present=False, now=t0 + 620600, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent_payloads), 3)

    def test_null_reset_at_fallback_keeps_state_until_recovery(self):
        t0 = 1_800_000_000
        sent_payloads = []

        def fake_urlopen(req, timeout=None):
            sent_payloads.append(json.loads(req.data.decode("utf-8")))
            return _FakeHTTPResponse(200)

        def claude_5h(used_percent):
            return {
                "claude": {
                    "status": 200,
                    "primary": {"window_minutes": 300, "used_percent": used_percent},
                    "secondary": {"window_minutes": 10080, "used_percent": 10.0},
                }
            }

        with mock.patch.object(aiq.urllib.request, "urlopen", side_effect=fake_urlopen):
            # Null reset_at fires once and persists reset_at=None
            self._run_main(claude_5h(85.0), agy_present=False, now=t0, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent_payloads), 1)
            self.assertEqual(
                aiq.load_webhook_state(self.webhook_state_file)["alerts"]["claude:low_5h"],
                {"sent_at": t0, "reset_at": None},
            )

            # >2h later still null reset_at -> stays suppressed
            self._run_main(claude_5h(90.0), agy_present=False, now=t0 + 10000, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent_payloads), 1)

            # Recovery clears state; subsequent drop fires again
            self._run_main(claude_5h(20.0), agy_present=False, now=t0 + 10300, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertNotIn("claude:low_5h", aiq.load_webhook_state(self.webhook_state_file)["alerts"])
            self._run_main(claude_5h(85.0), agy_present=False, now=t0 + 10600, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent_payloads), 2)

            # Known reset_at R1 followed by transient null reset_at preserves R1
            r1 = t0 + 200000
            r2 = r1 + 604800
            self._run_main(
                {"codex": {"as_of": t0 + 10900, "secondary": {"window_minutes": 10080, "used_percent": 90.0, "reset_at": r1}}},
                agy_present=False,
                now=t0 + 10900,
                env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
            )
            self.assertEqual(len(sent_payloads), 3)

            self._run_main(
                {"codex": {"as_of": t0 + 11200, "secondary": {"window_minutes": 10080, "used_percent": 91.0}}},
                agy_present=False,
                now=t0 + 11200,
                env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
            )
            self.assertEqual(len(sent_payloads), 3)
            self.assertEqual(
                aiq.load_webhook_state(self.webhook_state_file)["alerts"]["codex:low_7d"],
                {"sent_at": t0 + 10900, "reset_at": r1},
            )

            self._run_main(
                {"codex": {"as_of": t0 + 11500, "secondary": {"window_minutes": 10080, "used_percent": 91.0, "reset_at": r1}}},
                agy_present=False,
                now=t0 + 11500,
                env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
            )
            self.assertEqual(len(sent_payloads), 3)

            self._run_main(
                {"codex": {"as_of": t0 + 605000, "secondary": {"window_minutes": 10080, "used_percent": 91.0, "reset_at": r2}}},
                agy_present=False,
                now=t0 + 605000,
                env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
            )
            self.assertEqual(len(sent_payloads), 4)

    def test_error_alert_dedupes_until_resolved_and_resends_on_recurrence(self):
        t0 = 1_800_000_000
        healthy_claude = {
            "claude": {
                "status": 200,
                "primary": {"window_minutes": 300, "used_percent": 10.0},
                "secondary": {"window_minutes": 10080, "used_percent": 10.0},
            }
        }
        healthy_agy = {
            "status": "SUCCESS",
            "command": {
                "data": {
                    "groups": [
                        {
                            "buckets": [
                                {"id": "gemini-5h", "remaining_fraction": 0.9},
                                {"id": "gemini-weekly", "remaining_fraction": 0.9},
                            ]
                        }
                    ]
                }
            },
        }
        cases = [
            (
                "auth_expired",
                "claude",
                "auth_expired",
                {"claude": {"error": "auth-expired-no-refresh"}},
                healthy_claude,
                {},
                {},
                False,
            ),
            (
                "error",
                "gemini",
                "error",
                {},
                {},
                {"error": "agy-timeout"},
                healthy_agy,
                True,
            ),
        ]

        for name, prov, kind, err_data, ok_data, err_agy, ok_agy, agy_present in cases:
            with self.subTest(kind=name):
                for p in (self.webhook_state_file, self.state_file):
                    if os.path.exists(p):
                        os.unlink(p)

                sent_payloads = []

                def fake_urlopen(req, timeout=None):
                    sent_payloads.append(json.loads(req.data.decode("utf-8")))
                    return _FakeHTTPResponse(200)

                with mock.patch.object(aiq.urllib.request, "urlopen", side_effect=fake_urlopen):
                    # 1) Initial error fires once (generic error requires 2 consecutive runs by default)
                    if kind == "error":
                        self._run_main(
                            err_data,
                            agy_data=err_agy,
                            agy_present=agy_present,
                            now=t0 - 300,
                            env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
                        )
                        self.assertEqual(len(sent_payloads), 0)
                    self._run_main(
                        err_data,
                        agy_data=err_agy,
                        agy_present=agy_present,
                        now=t0,
                        env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
                    )
                    self.assertEqual(len(sent_payloads), 1)
                    alert_key = f"{prov}:{kind}"
                    self.assertIn(alert_key, aiq.load_webhook_state(self.webhook_state_file)["alerts"])

                    # 2) Same error 1h and 4h later -> suppressed
                    for dt in (3600, 14400):
                        self._run_main(
                            err_data,
                            agy_data=err_agy,
                            agy_present=agy_present,
                            now=t0 + dt,
                            env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
                        )
                    self.assertEqual(len(sent_payloads), 1)

                    # 3) Error resolves (error=null) -> state cleared without sending
                    self._run_main(
                        ok_data,
                        agy_data=ok_agy,
                        agy_present=agy_present,
                        now=t0 + 14700,
                        env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
                    )
                    self.assertEqual(len(sent_payloads), 1)
                    self.assertNotIn(alert_key, aiq.load_webhook_state(self.webhook_state_file)["alerts"])

                    # 4) Same error recurs past cooldown -> sends again
                    self._run_main(
                        err_data,
                        agy_data=err_agy,
                        agy_present=agy_present,
                        now=t0 + 15000,
                        env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
                    )
                    if kind == "error":
                        self.assertEqual(len(sent_payloads), 1)
                        self._run_main(
                            err_data,
                            agy_data=err_agy,
                            agy_present=agy_present,
                            now=t0 + 15300,
                            env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
                        )
                    self.assertEqual(len(sent_payloads), 2)

    def test_flapping_codex_error_suppressed_by_threshold_and_cooldown(self):
        t0 = 1_800_000_000
        healthy_codex = lambda ts: {
            "codex": {
                "as_of": ts,
                "primary": {"window_minutes": 300, "used_percent": 10.0, "reset_at": ts + 3600},
                "secondary": {"window_minutes": 10080, "used_percent": 20.0, "reset_at": ts + 86400},
            }
        }
        flapping_codex = lambda ts: {
            "codex": {
                "as_of": ts - 3600,
                "_source": "sqlite-snapshot",
                "_fresh_probe_error": "no-response-from-app-server",
                "primary": {"window_minutes": 300, "used_percent": 10.0, "reset_at": ts + 3600},
                "secondary": {"window_minutes": 10080, "used_percent": 20.0, "reset_at": ts + 86400},
            }
        }

        sent_payloads = []

        def fake_urlopen(req, timeout=None):
            sent_payloads.append(json.loads(req.data.decode("utf-8")))
            return _FakeHTTPResponse(200)

        with mock.patch.object(aiq.urllib.request, "urlopen", side_effect=fake_urlopen):
            # Scenario A: Single-tick blips interspersed with ok runs (20:17, 21:06, 21:34 pattern) -> 0 alerts
            for offset, is_fail in (
                (0, True),
                (300, False),
                (2940, True),
                (3240, False),
                (4620, True),
                (4920, False),
            ):
                payload = flapping_codex(t0 + offset) if is_fail else healthy_codex(t0 + offset)
                self._run_main(
                    payload,
                    agy_present=False,
                    now=t0 + offset,
                    env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
                )
                saved = aiq.load_webhook_state(self.webhook_state_file)
                expected_streaks = {"codex:error": 1} if is_fail else {}
                self.assertEqual(saved["error_streaks"], expected_streaks)
            self.assertEqual(len(sent_payloads), 0)

            # Scenario B: Persistent 2-tick failure alerts once, recovers, then flaps again during 4h cooldown
            t1 = t0 + 10000
            self._run_main(flapping_codex(t1), agy_present=False, now=t1, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent_payloads), 0)
            self._run_main(flapping_codex(t1 + 300), agy_present=False, now=t1 + 300, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent_payloads), 1)
            self.assertEqual(sent_payloads[0]["triggers"][0]["error"], "no-response-from-app-server")
            alert_ts = t1 + 300

            # Recovers -> alerts cleared, error_cooldowns retained
            self._run_main(healthy_codex(alert_ts + 300), agy_present=False, now=alert_ts + 300, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            saved_rec = aiq.load_webhook_state(self.webhook_state_file)
            self.assertEqual(saved_rec["alerts"], {})
            self.assertEqual(saved_rec["error_cooldowns"], {"codex:error": alert_ts})
            self.assertEqual(saved_rec["error_streaks"], {})

            # Repeated 2-tick failures at +49m and +77m -> still suppressed during 4h cooldown
            for base_dt in (2940, 4620):
                self._run_main(flapping_codex(alert_ts + base_dt), agy_present=False, now=alert_ts + base_dt, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
                self._run_main(flapping_codex(alert_ts + base_dt + 300), agy_present=False, now=alert_ts + base_dt + 300, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
                self._run_main(healthy_codex(alert_ts + base_dt + 600), agy_present=False, now=alert_ts + base_dt + 600, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent_payloads), 1)

            # After 4h cooldown expires -> next 2-tick failure alerts again
            after_cd = alert_ts + 14400
            self._run_main(flapping_codex(after_cd), agy_present=False, now=after_cd, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent_payloads), 1)
            self._run_main(flapping_codex(after_cd + 300), agy_present=False, now=after_cd + 300, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent_payloads), 2)

        # Scenario C: Explicit threshold=1 + cooldown=3600 snoozes immediate re-failures across brief recovery
        for p in (self.webhook_state_file, self.state_file):
            if os.path.exists(p):
                os.unlink(p)
        sent_c = []
        with mock.patch.object(
            aiq.urllib.request,
            "urlopen",
            side_effect=lambda req, timeout=None: sent_c.append(json.loads(req.data.decode("utf-8"))) or _FakeHTTPResponse(200),
        ):
            env_c = {
                "AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL,
                "AI_QUOTA_WEBHOOK_ERROR_THRESHOLD": "1",
                "AI_QUOTA_WEBHOOK_ERROR_COOLDOWN": "3600",
            }
            self._run_main(flapping_codex(t0), agy_present=False, now=t0, env=env_c)
            self.assertEqual(len(sent_c), 1)
            self._run_main(healthy_codex(t0 + 300), agy_present=False, now=t0 + 300, env=env_c)
            self._run_main(flapping_codex(t0 + 1800), agy_present=False, now=t0 + 1800, env=env_c)
            self._run_main(healthy_codex(t0 + 2100), agy_present=False, now=t0 + 2100, env=env_c)
            self._run_main(flapping_codex(t0 + 3599), agy_present=False, now=t0 + 3599, env=env_c)
            self.assertEqual(len(sent_c), 1)
            self._run_main(healthy_codex(t0 + 3599), agy_present=False, now=t0 + 3599, env=env_c)
            self._run_main(flapping_codex(t0 + 3600), agy_present=False, now=t0 + 3600, env=env_c)
            self.assertEqual(len(sent_c), 2)

    def test_error_cooldown_does_not_suppress_auth_expired_or_other_conditions(self):
        t0 = 1_800_000_000
        sent = []

        def fake_urlopen(req, timeout=None):
            sent.append(json.loads(req.data.decode("utf-8")))
            return _FakeHTTPResponse(200)

        codex_err = lambda ts: {
            "codex": {"as_of": ts - 300, "_fresh_probe_error": "no-response-from-app-server"},
            "claude": {"status": 200, "primary": {"window_minutes": 300, "used_percent": 10.0}},
        }
        codex_ok = lambda ts: {
            "codex": {
                "as_of": ts,
                "primary": {"window_minutes": 300, "used_percent": 10.0, "reset_at": ts + 3600},
                "secondary": {"window_minutes": 10080, "used_percent": 20.0, "reset_at": ts + 86400},
            },
            "claude": {"status": 200, "primary": {"window_minutes": 300, "used_percent": 10.0}},
        }

        with mock.patch.object(aiq.urllib.request, "urlopen", side_effect=fake_urlopen):
            # 1) Trigger codex:error and recover so codex:error enters 4h cooldown
            self._run_main(codex_err(t0), agy_present=False, now=t0, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self._run_main(codex_err(t0 + 300), agy_present=False, now=t0 + 300, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self._run_main(codex_ok(t0 + 600), agy_present=False, now=t0 + 600, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent), 1)

            # 2) While codex:error is snoozed: codex:low_7d fires immediately
            self._run_main(
                {
                    "codex": {
                        "as_of": t0 + 900,
                        "secondary": {"window_minutes": 10080, "used_percent": 90.0, "reset_at": t0 + 86400},
                    }
                },
                agy_present=False,
                now=t0 + 900,
                env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
            )
            self.assertEqual(len(sent), 2)
            self.assertEqual({(t["provider"], t["condition"]) for t in sent[1]["triggers"]}, {("codex", "low_7d")})

            # 3) claude:error fires independently after its own 2-run streak
            claude_err_data = {"claude": {"error": "probe-failed: timeout"}}
            self._run_main(claude_err_data, agy_present=False, now=t0 + 1200, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent), 2)
            self._run_main(claude_err_data, agy_present=False, now=t0 + 1500, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent), 3)
            self.assertEqual({(t["provider"], t["condition"]) for t in sent[2]["triggers"]}, {("claude", "error")})

            # 4) codex:auth_expired fires immediately (no threshold delay, not blocked by codex:error cooldown)
            self._run_main(
                {"codex": {"as_of": t0, "_fresh_probe_error": "auth-expired"}},
                agy_present=False,
                now=t0 + 1800,
                env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
            )
            self.assertEqual(len(sent), 4)
            self.assertEqual({(t["provider"], t["condition"]) for t in sent[3]["triggers"]}, {("codex", "auth_expired")})

            # 5) claude:auth_expired resolves and immediately recurs 5m later -> fires immediately both times
            self._run_main({"claude": {"error": "auth-expired-no-refresh"}}, agy_present=False, now=t0 + 2100, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent), 5)
            self._run_main({"claude": {"status": 200, "primary": {"window_minutes": 300, "used_percent": 10.0}}}, agy_present=False, now=t0 + 2400, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self._run_main({"claude": {"error": "auth-expired-no-refresh"}}, agy_present=False, now=t0 + 2700, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent), 6)

    def test_suppressed_error_persisting_past_cooldown_alerts_when_cooldown_expires(self):
        t0 = 1_800_000_000
        err_data = {"codex": {"as_of": t0 - 300, "_fresh_probe_error": "no-response-from-app-server"}}
        ok_data = {"codex": {"as_of": t0, "secondary": {"window_minutes": 10080, "used_percent": 10.0}}}
        sent = []

        with mock.patch.object(
            aiq.urllib.request,
            "urlopen",
            side_effect=lambda req, timeout=None: sent.append(json.loads(req.data.decode("utf-8"))) or _FakeHTTPResponse(200),
        ):
            # Alert #1 at t0 + 300
            self._run_main(err_data, agy_present=False, now=t0, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self._run_main(err_data, agy_present=False, now=t0 + 300, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent), 1)
            alert1 = t0 + 300

            # Brief recovery clears alerts but keeps cooldown
            self._run_main(ok_data, agy_present=False, now=alert1 + 300, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})

            # Recurs within cooldown and stays failing past cooldown expiry
            for dt in (1800, 3600, 14399):
                self._run_main(err_data, agy_present=False, now=alert1 + dt, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
                self.assertEqual(len(sent), 1)

            # Once cooldown expires, the still-failing error fires alert #2 immediately
            self._run_main(err_data, agy_present=False, now=alert1 + 14400, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent), 2)

            # Continues failing continuously past a second cooldown window -> remains deduplicated
            for dt in (18000, 30000):
                self._run_main(err_data, agy_present=False, now=alert1 + dt, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent), 2)

    def test_error_env_var_overrides_invalid_fallbacks_and_edge_cases(self):
        t0 = 1_800_000_000
        err_data = {"codex": {"as_of": t0 - 300, "_fresh_probe_error": "no-response-from-app-server"}}
        ok_data = {"codex": {"as_of": t0, "secondary": {"window_minutes": 10080, "used_percent": 10.0}}}
        sent = []

        def fake_urlopen(req, timeout=None):
            sent.append(json.loads(req.data.decode("utf-8")))
            return _FakeHTTPResponse(200)

        with mock.patch.object(aiq.urllib.request, "urlopen", side_effect=fake_urlopen):
            # 1) Invalid env vars fall back to defaults (threshold=2, cooldown=14400)
            bad_env = {
                "AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL,
                "AI_QUOTA_WEBHOOK_ERROR_THRESHOLD": "0",
                "AI_QUOTA_WEBHOOK_ERROR_COOLDOWN": "-5",
            }
            self._run_main(err_data, agy_present=False, now=t0, env=bad_env)
            self.assertEqual(len(sent), 0)
            self._run_main(err_data, agy_present=False, now=t0 + 300, env=bad_env)
            self.assertEqual(len(sent), 1)
            self._run_main(ok_data, agy_present=False, now=t0 + 600, env=bad_env)
            self._run_main(err_data, agy_present=False, now=t0 + 900, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL, "AI_QUOTA_WEBHOOK_ERROR_THRESHOLD": "abc", "AI_QUOTA_WEBHOOK_ERROR_COOLDOWN": "nan"})
            self._run_main(err_data, agy_present=False, now=t0 + 1200, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL, "AI_QUOTA_WEBHOOK_ERROR_THRESHOLD": "abc", "AI_QUOTA_WEBHOOK_ERROR_COOLDOWN": "nan"})
            self.assertEqual(len(sent), 1)

            # 2) COOLDOWN=0 disables post-recovery cooldown, THRESHOLD=3 requires 3 consecutive runs
            for p in (self.webhook_state_file, self.state_file):
                if os.path.exists(p):
                    os.unlink(p)
            sent.clear()
            env_t3 = {
                "AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL,
                "AI_QUOTA_WEBHOOK_ERROR_THRESHOLD": "3",
                "AI_QUOTA_WEBHOOK_ERROR_COOLDOWN": "0",
            }
            for step in (0, 300):
                self._run_main(err_data, agy_present=False, now=t0 + step, env=env_t3)
                self.assertEqual(len(sent), 0)
            self._run_main(err_data, agy_present=False, now=t0 + 600, env=env_t3)
            self.assertEqual(len(sent), 1)
            self._run_main(ok_data, agy_present=False, now=t0 + 900, env=env_t3)
            self.assertEqual(aiq.load_webhook_state(self.webhook_state_file)["error_cooldowns"], {})
            for step in (1200, 1500, 1800):
                self._run_main(err_data, agy_present=False, now=t0 + step, env=env_t3)
            self.assertEqual(len(sent), 2)

            # 3) Direct transition error -> auth_expired clears active error alert and fires auth_expired immediately
            self._run_main(
                {"codex": {"as_of": t0, "_fresh_probe_error": "auth-expired"}},
                agy_present=False,
                now=t0 + 2100,
                env=env_t3,
            )
            self.assertEqual(len(sent), 3)
            self.assertEqual(sent[2]["triggers"][0]["condition"], "auth_expired")
            saved_trans = aiq.load_webhook_state(self.webhook_state_file)
            self.assertNotIn("codex:error", saved_trans["alerts"])
            self.assertNotIn("codex:error", saved_trans["error_streaks"])

            # 4) Upgrade carry-over: pre-cooldown alerts["codex:error"] resolving within cooldown carries into error_cooldowns
            with open(self.webhook_state_file, "w", encoding="utf-8") as fh:
                json.dump({"alerts": {"codex:error": {"sent_at": t0}}}, fh)
            sent.clear()
            self._run_main(ok_data, agy_present=False, now=t0 + 300, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            carried = aiq.load_webhook_state(self.webhook_state_file)
            self.assertEqual(carried["error_cooldowns"], {"codex:error": t0})
            self._run_main(err_data, agy_present=False, now=t0 + 600, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self._run_main(err_data, agy_present=False, now=t0 + 900, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(sent), 0)

        # 5) Webhook POST failure on reaching error threshold does NOT record alerts or cooldowns and retries next tick
        for p in (self.webhook_state_file, self.state_file):
            if os.path.exists(p):
                os.unlink(p)
        attempts = []

        def flaky_urlopen(req, timeout=None):
            attempts.append(json.loads(req.data.decode("utf-8")))
            if len(attempts) == 1:
                raise TimeoutError("timed out")
            return _FakeHTTPResponse(200)

        with mock.patch.object(aiq.urllib.request, "urlopen", side_effect=flaky_urlopen):
            self._run_main(err_data, agy_present=False, now=t0, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(attempts), 0)
            self._run_main(err_data, agy_present=False, now=t0 + 300, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(attempts), 1)
            mid_state = aiq.load_webhook_state(self.webhook_state_file)
            self.assertEqual(mid_state["alerts"], {})
            self.assertEqual(mid_state["error_cooldowns"], {})
            self.assertEqual(mid_state["error_streaks"], {"codex:error": 2})

            # Next tick retries immediately without needing to rebuild the streak
            self._run_main(err_data, agy_present=False, now=t0 + 600, env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL})
            self.assertEqual(len(attempts), 2)
            done_state = aiq.load_webhook_state(self.webhook_state_file)
            self.assertIn("codex:error", done_state["alerts"])
            self.assertEqual(done_state["error_cooldowns"], {"codex:error": t0 + 600})
            self.assertEqual(done_state["error_streaks"], {})

    def test_corrupt_webhook_state_file_recovers(self):
        t0 = 1_800_000_000
        with open(self.webhook_state_file, "w", encoding="utf-8") as fh:
            fh.write("{corrupt-json")
        loaded = aiq.load_webhook_state(self.webhook_state_file)
        self.assertEqual(loaded, {"alerts": {}, "error_cooldowns": {}, "error_streaks": {}})

        with open(self.webhook_state_file, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "alerts": {
                        "bad_bool": {"sent_at": True},
                        "bad_type": "x",
                        "bad_reset": {"sent_at": 1234, "reset_at": True},
                        "ok": {"sent_at": 1234},
                    },
                    "error_cooldowns": {
                        "codex:error": t0,
                        "codex:auth_expired": t0,
                        "claude:error": True,
                        "gemini:error": 0,
                        "bad_neg:error": -5,
                        "bad_str:error": "1234",
                    },
                    "error_streaks": {
                        "codex:error": 2,
                        "codex:auth_expired": 2,
                        "claude:error": True,
                        "gemini:error": 0,
                        "bad_neg:error": -1,
                    },
                },
                fh,
            )
        loaded2 = aiq.load_webhook_state(self.webhook_state_file)
        self.assertEqual(
            loaded2,
            {
                "alerts": {
                    "bad_reset": {"sent_at": 1234, "reset_at": None},
                    "ok": {"sent_at": 1234},
                },
                "error_cooldowns": {"codex:error": t0},
                "error_streaks": {"codex:error": 2},
            },
        )

        # Legacy cooldowns format migrates cleanly and backfills reset_at without duplicate send
        with open(self.webhook_state_file, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "cooldowns": {
                        "bad_bool": True,
                        "codex:low_7d": t0,
                        "claude:auth_expired": t0,
                        "gemini:error": t0,
                    }
                },
                fh,
            )
        loaded3 = aiq.load_webhook_state(self.webhook_state_file)
        self.assertEqual(
            loaded3,
            {
                "alerts": {
                    "codex:low_7d": {"sent_at": t0, "reset_at": None},
                    "claude:auth_expired": {"sent_at": t0},
                    "gemini:error": {"sent_at": t0},
                },
                "error_cooldowns": {"gemini:error": t0},
                "error_streaks": {},
            },
        )

        r1 = t0 + 200000
        with mock.patch.object(aiq.urllib.request, "urlopen") as mocked_open:
            rc, _ = self._run_main(
                {
                    "codex": {
                        "as_of": t0 + 10000,
                        "secondary": {"window_minutes": 10080, "used_percent": 90.0, "reset_at": r1},
                    }
                },
                agy_present=False,
                now=t0 + 10000,
                env={"AI_QUOTA_ORCA_WEBHOOK_URL": TEST_WEBHOOK_URL},
            )
        self.assertEqual(rc, 0)
        mocked_open.assert_not_called()
        migrated = aiq.load_webhook_state(self.webhook_state_file)
        self.assertEqual(migrated["alerts"], {"codex:low_7d": {"sent_at": t0, "reset_at": r1}})
        self.assertEqual(migrated["error_cooldowns"], {"gemini:error": t0})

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
