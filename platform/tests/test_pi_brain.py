"""pi_brain 单元测试与真实 Pi RPC 集成握手测试。"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

_SERVER = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "server"))
if _SERVER not in sys.path:
    sys.path.insert(0, _SERVER)

import pi_brain  # noqa: E402
import v3_calibration  # noqa: E402
import v3_db  # noqa: E402
import v3_dossier  # noqa: E402


class _StubAdapter(pi_brain.BrainAdapter):
    name = "pi"

    def __init__(self, *, ready: bool, reply: str = ""):
        self._ready = ready
        self._reply = reply

    def status(self, *, check_providers: bool = True) -> dict:
        return {
            "ok": True,
            "adapter": "pi",
            "brain_ready": self._ready,
            "providers": [
                {"id": "openai", "label": "OpenAI / ChatGPT 订阅", "ready": self._ready,
                 "auth_status": "ready" if self._ready else "not_ready", "login_cmd": "pi auth login openai"}
            ],
        }

    def list_models(self) -> dict:
        return {"ok": True, "models": [{"provider": "openai", "id": "gpt-5.4"}] if self._ready else []}

    def run_prompt(self, message: str, *, session_id=None, streaming_behavior=None, timeout=None) -> dict:
        return {"ok": True, "answer": self._reply, "tool_calls": [], "events": []}

    def abort(self) -> dict:
        return {"ok": True, "aborted": True}

    def stop(self) -> None:
        return None


class PiBrainUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name
        self.app = FastAPI()

        def fake_v3_run(endpoint, params=None):
            return {"ok": False, "error": {"code": "stub", "message": "not stubbed"}}

        v3_dossier.register(self.app, fake_v3_run, self.home)
        v3_calibration.register(self.app, fake_v3_run, self.home)
        pi_brain.register(self.app, fake_v3_run, self.home)
        self.client = TestClient(self.app)

    def tearDown(self):
        self.tmp.cleanup()

    def test_status_exposes_top_providers_without_secrets(self):
        res = self.client.get("/api/v3/brain/pi/status?check_providers=false")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["adapter"], "pi")
        provider_ids = {p["id"] for p in body["providers"]}
        for expected in ("openai", "google-ai-ultra", "anthropic", "google", "github-copilot", "deepseek", "xai"):
            self.assertIn(expected, provider_ids)

    def test_config_persists_and_validates(self):
        res = self.client.post("/api/v3/brain/pi/config", json={
            "adapter": "pi",
            "provider": "openai",
            "model": "gpt-5.4",
            "thinking": "high",
            "default_depth": "full",
            "timeout_seconds": 240,
        })
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["ok"])
        cfg = res.json()["config"]
        self.assertEqual(cfg["provider"], "openai")
        self.assertEqual(cfg["thinking"], "high")
        self.assertEqual(cfg["timeout_seconds"], 240)

        bad = self.client.post("/api/v3/brain/pi/config", json={"thinking": "galaxy-brain"})
        self.assertEqual(bad.status_code, 200)
        self.assertFalse(bad.json()["ok"])

    def test_analyze_returns_dossier_honestly_when_no_provider_ready(self):
        fake_dossier = {
            "ok": True,
            "dossier_id": "dos_test123",
            "ticker": "SH.600519",
            "market": "SH",
            "depth": "quick",
            "as_of": "2026-01-28",
            "coverage_score": 0.88,
            "coverage": {"score": 0.88, "ok": 7, "degraded": 1, "missing": 0, "total": 8, "confidence_cap": "high"},
            "conflict_matrix": [],
            "dimensions": {
                "market": {"ok": True, "status": "ok", "source": "akshare", "as_of": "2026-01-28",
                           "summary": "最新收盘 1500", "data": {"metrics": {"latest_close": 1500.0}}, "error": None, "ms": 10},
            },
        }
        with mock.patch.object(pi_brain.v3_dossier, "build_dossier", return_value=fake_dossier):
            body = pi_brain.analyze_with_pi(
                lambda *a, **kw: {}, self.home,
                {"ticker": "SH.600519", "depth": "quick"},
                adapter=_StubAdapter(ready=False),
            )
            self.assertTrue(body["ok"])
            self.assertFalse(body["brain_ready"])
            self.assertEqual(body["mode"], "dossier_only")
            self.assertEqual(body["dossier"]["dossier_id"], "dos_test123")
            self.assertTrue(body["brain_notice"])

    def test_analyze_with_structured_json_records_calibration(self):
        fake_dossier = {
            "ok": True,
            "dossier_id": "dos_rec1",
            "ticker": "SH.600519",
            "market": "SH",
            "depth": "quick",
            "as_of": "2026-01-28",
            "coverage_score": 0.9,
            "coverage": {"score": 0.9, "ok": 7, "degraded": 1, "missing": 0, "total": 8, "confidence_cap": "high"},
            "conflict_matrix": [],
            "dimensions": {
                "market": {"ok": True, "status": "ok", "source": "akshare", "as_of": "2026-01-28",
                           "summary": "最新收盘 1500", "data": {"metrics": {"latest_close": 1500.0}}, "error": None, "ms": 10},
            },
        }
        fake_reply = (
            "综合研判：基本面与动量一致。\n"
            "```json\n"
            '{"rating":"Overweight","confidence":0.72,"entry_price":1500.0,'
            '"invalidation_price":1410.0,"invalidation_rule":"跌破60日线",'
            '"thesis":"量价与基本面共振"}\n'
            "```"
        )
        with mock.patch.object(pi_brain.v3_dossier, "build_dossier", return_value=fake_dossier):
            body = pi_brain.analyze_with_pi(
                lambda *a, **kw: {}, self.home,
                {"ticker": "SH.600519", "depth": "quick", "record_calibration": True},
                adapter=_StubAdapter(ready=True, reply=fake_reply),
            )
            self.assertTrue(body["ok"])
            self.assertTrue(body["brain_ready"])
            self.assertEqual(body["mode"], "full_synthesis")
            self.assertEqual(body["structured_decision"]["rating"], "Overweight")
            self.assertIsNotNone(body["calibration_record"])
            self.assertEqual(body["calibration_record"]["ticker"], "SH.600519")


class PiRpcIntegrationTests(unittest.TestCase):
    """验证真实 `pi --mode rpc` 进程启动、JSONL 握手（get_state / get_available_models）与安全退出。"""

    @unittest.skipUnless(shutil.which("pi"), "pi CLI 未安装，跳过真实 RPC 握手测试")
    def test_real_pi_rpc_handshake(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = pi_brain.PiRpcRuntime(
                pi_bin=shutil.which("pi"),
                home=tmp,
                config={"thinking": "medium"},
            )
            try:
                state = runtime.send_command({"type": "get_state"}, timeout=15.0)
                self.assertTrue(state.get("ok"), state)
                self.assertIn("thinkingLevel", state.get("data", {}))
                models = runtime.send_command({"type": "get_available_models"}, timeout=15.0)
                self.assertTrue(models.get("ok"), models)
                self.assertIsInstance(models.get("data", {}).get("models"), list)
            finally:
                runtime.stop()


if __name__ == "__main__":
    unittest.main()
