"""Pi 登录授权：状态/发起/提交/退出，且响应绝不回显密钥或 token。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

_PLATFORM = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _PLATFORM not in sys.path:
    sys.path.insert(0, _PLATFORM)

from server import pi_auth, pi_brain  # noqa: E402


class _FakeAdapter:
    def __init__(self):
        self.stopped = 0
        self.ready = False

    def check_providers(self):
        return [{
            "id": "openai",
            "label": "OpenAI",
            "auth_type": "subscription_or_api",
            "ready": self.ready,
            "status": "ready" if self.ready else "not_ready",
            "reason": "已就绪" if self.ready else "未登录",
        }, {
            "id": "deepseek",
            "label": "DeepSeek API",
            "auth_type": "api_key",
            "ready": False,
            "status": "not_ready",
            "reason": "未登录",
        }]

    def stop(self):
        self.stopped += 1


def _oauth_spawn(session, argv):
    session._ingest(
        "Open this URL to sign in:\n"
        "  https://auth.example.test/oauth?client_id=demo\n"
        "Complete login in your browser, or paste the final redirect URL here: "
        "(http://127.0.0.1:1455/auth/callback): "
    )


def _apikey_spawn(session, argv):
    session._ingest("Enter DeepSeek API key: ")


class PiAuthUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name
        self.adapter = _FakeAdapter()
        pi_auth._MANAGERS.clear()
        self.manager = pi_auth.PiAuthManager(self.home, spawn=_oauth_spawn)
        pi_auth._MANAGERS[self.home] = self.manager
        self.app = FastAPI()
        pi_brain.register(self.app, lambda *a, **k: {"ok": False}, self.home)
        self.client = TestClient(self.app)
        self.adapter_patch = mock.patch.object(pi_auth, "get_adapter", return_value=self.adapter)
        self.bin_patch = mock.patch.object(self.manager, "resolve_bin", return_value="/usr/bin/pi")
        self.adapter_patch.start()
        self.bin_patch.start()

    def tearDown(self):
        self.adapter_patch.stop()
        self.bin_patch.stop()
        pi_auth._MANAGERS.clear()
        self.tmp.cleanup()

    def test_status_never_echoes_secrets(self):
        res = self.client.get("/api/v3/brain/pi/auth")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body["ok"])
        dumped = json.dumps(body)
        self.assertNotIn("sk-", dumped)
        self.assertNotRegex(dumped, r'"(access_token|refresh_token|apiKey|api_key_value)"')
        self.assertIn("openai", {row["id"] for row in body["providers"]})

    def test_oauth_login_exposes_clickable_url_without_secrets(self):
        res = self.client.post("/api/v3/brain/pi/auth/login", json={"provider": "openai", "method": "oauth"})
        body = res.json()
        self.assertTrue(body["ok"], body)
        session = body["session"]
        self.assertEqual(session["provider"], "openai")
        self.assertTrue(session["auth_url"].startswith("https://auth.example.test/oauth"))
        self.assertIn(session["phase"], ("waiting_input", "waiting_browser"))
        dumped = json.dumps(body)
        self.assertNotIn("sk-", dumped)

    def test_submit_does_not_echo_value(self):
        self.client.post("/api/v3/brain/pi/auth/login", json={"provider": "openai"})
        secret = "https://127.0.0.1:1455/auth/callback?code=super-secret-code"
        res = self.client.post("/api/v3/brain/pi/auth/submit", json={"value": secret})
        dumped = json.dumps(res.json())
        self.assertNotIn(secret, dumped)
        self.assertNotIn("super-secret-code", dumped)

    def test_api_key_prompt_is_secret_and_value_not_returned(self):
        self.manager._spawn = _apikey_spawn
        res = self.client.post("/api/v3/brain/pi/auth/login", json={"provider": "deepseek", "method": "api_key"})
        session = res.json()["session"]
        self.assertTrue(session["prompt_secret"])
        key = "sk-deepseek-secret-value-123"
        submitted = self.client.post("/api/v3/brain/pi/auth/submit", json={"value": key})
        dumped = json.dumps(submitted.json())
        self.assertNotIn(key, dumped)

    def test_unknown_provider_rejected(self):
        res = self.client.post("/api/v3/brain/pi/auth/login", json={"provider": "not-a-provider"})
        self.assertFalse(res.json()["ok"])
        self.assertEqual(res.json()["error"]["code"], "pi-auth/unknown-provider")

    def test_logout_stops_runtime_and_hides_secrets(self):
        def runner(argv, timeout):
            self.assertEqual(argv[-2:], ["logout", "openai"])
            return 0, "Logged out openai", ""

        self.manager._runner = runner
        res = self.client.post("/api/v3/brain/pi/auth/logout", json={"provider": "openai"})
        body = res.json()
        self.assertTrue(body["ok"], body)
        self.assertGreaterEqual(self.adapter.stopped, 1)
        self.assertNotIn("sk-", json.dumps(body))

    def test_cancel_clears_active_session(self):
        self.client.post("/api/v3/brain/pi/auth/login", json={"provider": "openai"})
        res = self.client.post("/api/v3/brain/pi/auth/cancel")
        self.assertTrue(res.json()["ok"])
        self.assertEqual(res.json()["session"]["phase"], "cancelled")
        self.assertEqual(res.json()["session"]["message"], "已取消登录")


class PiAuthLivePtyTests(unittest.TestCase):
    def test_openai_login_pty_yields_url_then_cancel(self):
        if not pi_auth.PiAuthManager(tempfile.gettempdir()).resolve_bin():
            self.skipTest("pi CLI 未安装")
        home = tempfile.mkdtemp()
        manager = pi_auth.PiAuthManager(home)
        try:
            started = manager.start_login("openai", "oauth")
            self.assertTrue(started["ok"], started)
            session = started["session"]
            self.assertTrue(session.get("auth_url"), session)
            self.assertTrue(str(session["auth_url"]).startswith("http"))
            dumped = json.dumps(started)
            self.assertNotIn("sk-", dumped)
        finally:
            manager.cancel()
