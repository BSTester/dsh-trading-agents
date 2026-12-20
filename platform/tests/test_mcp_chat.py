"""Agent 对话面 ``/mcp/chat``：全量只读数据 + 本地模拟盘操作，继续禁止富途实盘。

``/mcp/ro`` 仍是研究 profile 的只读闸门；本文件只断言对话面自己的放行/拒绝边界，
以及凭据状态不回密钥、模拟盘下单走既有引擎。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SERVER = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "server"))
if _SERVER not in sys.path:
    sys.path.insert(0, _SERVER)

from server import app as app_module  # noqa: E402
from server import mcp_discovery, v3_mcp  # noqa: E402


class _DummyScheduler:
    def start(self):
        return None

    def stop(self):
        return None


class _DummyPush:
    async def start(self):
        return False

    async def stop(self):
        return None


def build_offline_app(home):
    def fake_handle(endpoint, payload=None):
        return {"ok": True, "endpoint": endpoint, "payload": payload or {}}

    patcher = mock.patch.object(app_module, "create_handler", lambda *args, **kwargs: fake_handle)
    patcher.start()
    try:
        return app_module.create_app(
            home=str(home), dist=str(home), config={},
            scheduler=_DummyScheduler(), futu=object(),
            push=_DummyPush(), mcp_surface=mcp_discovery.DISCOVERY)
    finally:
        patcher.stop()


def envelope(result):
    return json.loads(result.content[0].text)


class ChatSurfaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = Path(tempfile.mkdtemp(prefix="v3-mcp-chat-"))
        cls.app = build_offline_app(cls.home)
        cls.proxy = cls.app.state.mcp_chat_discovery

    def test_chat_surface_is_discovery_six_tools(self):
        names = [tool.name for tool in asyncio.run(self.app.state.mcp_chat.list_tools())]
        self.assertEqual(names, list(mcp_discovery.DIRECT_KEEP) + list(mcp_discovery.PROXY_NAMES))
        ro_names = [tool.name for tool in asyncio.run(self.app.state.mcp_ro.list_tools())]
        self.assertEqual(names, ro_names)

    def test_allow_set_covers_requested_reads_and_paper_writes(self):
        allowed = self.proxy.chat_allowed
        for name in (
            "series", "f10_detail", "rt_ticker", "account_positions", "rules", "plan",
            "v3_credentials", "v3_paper_account", "v3_paper_orders", "v3_paper_fills",
            "v3_paper_ledger", "v3_settings", "v3_sources_status", "v3_orderbook",
            "v3_market", "v3_risk", "v3_factors_matrix", "v3_research",
            "v3_paper_order", "v3_paper_cancel", "v3_paper_config", "v3_paper_reset",
            "v3_strategy_run", "v3_brain_pi_publish", "v3_brain_pi_config",
            "v3_calibration_record",
        ):
            self.assertIn(name, allowed, name)
        for name in (
            "trade_place", "trade_modify", "trade_cancel", "switch_mode", "plan_execute",
            "v3_oms_sync", "v3_sdk_prompt", "research_tasks_claim", "admin_prune_runs",
            "v3_brain_pi_chat", "v3_calibration_evaluate",
            "v3_brain_pi_auth_login", "v3_brain_pi_auth_submit",
            "v3_brain_pi_auth_cancel", "v3_brain_pi_auth_logout",
        ):
            self.assertNotIn(name, allowed, name)
        # /mcp/ro 继续 fail-closed：基础只读件与凭据状态仍不放行
        self.assertNotIn("series", self.app.state.mcp_ro_discovery.ro_allowed)
        self.assertNotIn("v3_credentials", self.app.state.mcp_ro_discovery.ro_allowed)
        self.assertNotIn("v3_paper_order", self.app.state.mcp_ro_discovery.ro_allowed)

    def test_list_tools_marks_chat_callable(self):
        async def runner():
            return await self.app.state.mcp_chat.call_tool(
                "list_tools", {"keyword": "series", "limit": 20})

        body = envelope(asyncio.run(runner()))
        self.assertTrue(body["ok"])
        cards = {card["name"]: card for card in body["cards"]}
        self.assertIn("series", cards)
        self.assertTrue(cards["series"]["chatCallable"])

        async def denied():
            return await self.app.state.mcp_chat.call_tool(
                "list_tools", {"keyword": "trade_place", "limit": 20})

        denied_body = envelope(asyncio.run(denied()))
        trade = next(card for card in denied_body["cards"] if card["name"] == "trade_place")
        self.assertFalse(trade["chatCallable"])
        self.assertIn(mcp_discovery.CHAT_NOT_CALLABLE, trade["chatNote"])

    def test_previously_denied_reads_are_forwarded(self):
        async def runner():
            out = {}
            for name, arguments in (
                ("series", {"ticker": "SH.600519"}),
                ("f10_detail", {"code": "US.AAPL", "section": "valuation_detail"}),
                ("rt_ticker", {"code": "HK.00700"}),
                ("account_positions", {}),
                ("rules", {}),
                ("plan", {}),
                ("v3_credentials", {"action": "status"}),
                ("v3_paper_account", {}),
            ):
                out[name] = await self.app.state.mcp_chat.call_tool(
                    "call_tool", {"name": name, "arguments": arguments})
            return out

        out = asyncio.run(runner())
        for name, result in out.items():
            with self.subTest(tool=name):
                body = envelope(result)
                self.assertNotEqual(body.get("error", {}).get("code"),
                                    mcp_discovery.DENIED_BY_POLICY_CODE, name)

    def test_credentials_status_exposes_no_secret_and_save_stays_blocked(self):
        secret = "super-secret-tushare-token-value"
        cred_path = self.home / "v3-credentials.json"
        cred_path.write_text(json.dumps({
            "tushare_token": {"value": secret, "updated_at": "2026-12-20T00:00:00Z"}
        }), encoding="utf-8")

        async def status():
            return await self.app.state.mcp_chat.call_tool(
                "call_tool", {"name": "v3_credentials", "arguments": {"action": "status"}})

        body = envelope(asyncio.run(status()))
        dumped = json.dumps(body, ensure_ascii=False)
        self.assertNotIn(secret, dumped)
        self.assertNotEqual(body.get("error", {}).get("code"),
                            mcp_discovery.DENIED_BY_POLICY_CODE)

        async def save():
            return await self.app.state.mcp_chat.call_tool(
                "call_tool", {"name": "v3_credentials",
                              "arguments": {"action": "save", "key": "tushare_token",
                                            "value": secret}})

        save_body = envelope(asyncio.run(save()))
        self.assertFalse(save_body["ok"])
        self.assertEqual(save_body["error"]["code"], v3_mcp.CREDENTIALS_WEB_ONLY_CODE)
        self.assertNotIn(secret, json.dumps(save_body, ensure_ascii=False))

    def test_live_and_mode_writes_are_denied_before_handler(self):
        denied = ("trade_place", "trade_cancel", "switch_mode", "plan_execute", "v3_oms_sync")

        async def runner():
            out = {}
            for name in denied:
                out[name] = await self.app.state.mcp_chat.call_tool(
                    "call_tool", {"name": name, "arguments": {}})
            return out

        out = asyncio.run(runner())
        for name, result in out.items():
            with self.subTest(tool=name):
                body = envelope(result)
                self.assertFalse(body["ok"])
                self.assertEqual(body["error"]["code"], mcp_discovery.DENIED_BY_POLICY_CODE)

    def test_paper_order_goes_through_existing_engine_and_risk(self):
        async def place():
            return await self.app.state.mcp_chat.call_tool(
                "call_tool", {"name": "v3_paper_order", "arguments": {
                    "symbol": "US.AAPL", "side": "BUY", "qty": 1,
                    "order_type": "MARKET", "market_price": 200.0,
                    "reason": "mcp-chat-test",
                }})

        placed = envelope(asyncio.run(place()))
        self.assertTrue(placed.get("ok"), placed)
        order_id = (placed.get("order") or {}).get("order_id") or placed.get("order_id")
        self.assertTrue(order_id, placed)

        async def bad_lot():
            return await self.app.state.mcp_chat.call_tool(
                "call_tool", {"name": "v3_paper_order", "arguments": {
                    "symbol": "SH.601318", "side": "BUY", "qty": 50,
                    "order_type": "MARKET", "market_price": 50.0,
                }})

        rejected = envelope(asyncio.run(bad_lot()))
        self.assertFalse(rejected.get("ok"), rejected)
        self.assertEqual(rejected.get("error", {}).get("code"), "paper/invalid-lot")

        async def account():
            return await self.app.state.mcp_chat.call_tool(
                "call_tool", {"name": "v3_paper_account", "arguments": {}})

        summary = envelope(asyncio.run(account()))
        self.assertTrue(summary.get("ok"), summary)

    def test_readonly_surface_still_denies_paper_order(self):
        async def runner():
            return await self.app.state.mcp_ro.call_tool(
                "call_tool", {"name": "v3_paper_order", "arguments": {
                    "symbol": "US.AAPL", "side": "BUY", "qty": 1,
                }})

        body = envelope(asyncio.run(runner()))
        self.assertEqual(body["error"]["code"], mcp_discovery.DENIED_BY_POLICY_CODE)


if __name__ == "__main__":
    unittest.main()
