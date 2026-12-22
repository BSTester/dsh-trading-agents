"""本地 SQLite 多市场模拟交易引擎 + 全机会自动交易管道 + 移除富途下单/实盘切换 单元与集成测试。"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx

from server import (
    app as app_module,
    paper_autotrade,
    paper_trading,
    store_access,
    trading,
)


def _fixed_fx():
    return {
        "CNY": {"rate": 1.0, "source": "identity", "as_of": "2026-12-20T00:00:00+00:00", "is_fallback": False},
        "HKD": {"rate": 0.92, "source": "test/fx", "as_of": "2026-12-20T00:00:00+00:00", "is_fallback": False},
        "USD": {"rate": 7.20, "source": "test/fx", "as_of": "2026-12-20T00:00:00+00:00", "is_fallback": False},
    }


class _DummyScheduler:
    alive = True
    last_error = None

    def start(self):
        return None

    def stop(self):
        return None


class _DummyPush:
    quote_cache = None

    async def start(self):
        return False

    async def stop(self):
        return None


class PaperTradingEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.day = "2026-12-20"
        self.engine = paper_trading.PaperTradingEngine(
            self.home,
            fx_provider=_fixed_fx,
            today_fn=lambda: self.day,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_shared_100k_cny_pool_across_a_hk_us_and_restart_persistence(self):
        init = self.engine.account_summary()
        self.assertEqual(init["initial_capital"], 100_000.0)
        self.assertEqual(init["cash_base"], 100_000.0)
        self.assertEqual(init["base_currency"], "CNY")
        self.assertTrue(init["auto_trade_enabled"])

        # 1) A股买入 SH.601318 200股 @ 50 CNY (~10,000 CNY)
        r_sh = self.engine.place_order(symbol="SH.601318", side="BUY", qty=200, price=50.0, order_type="MARKET")
        self.assertEqual(r_sh["order"]["status"], "filled")
        self.assertEqual(r_sh["order"]["currency"], "CNY")

        # 2) 港股买入 HK.00700 100股 @ 350 HKD (~32,200 CNY @ 0.92)
        r_hk = self.engine.place_order(symbol="HK.00700", side="BUY", qty=100, price=350.0, order_type="MARKET")
        self.assertEqual(r_hk["order"]["status"], "filled")
        self.assertEqual(r_hk["order"]["currency"], "HKD")
        self.assertAlmostEqual(r_hk["order"]["fx_rate"], 0.92, places=4)

        # 3) 美股买入 US.AAPL 10股 @ 200 USD (~14,400 CNY @ 7.20)
        r_us = self.engine.place_order(symbol="US.AAPL", side="BUY", qty=10, price=200.0, order_type="MARKET")
        self.assertEqual(r_us["order"]["status"], "filled")
        self.assertEqual(r_us["order"]["currency"], "USD")
        self.assertAlmostEqual(r_us["order"]["fx_rate"], 7.20, places=4)

        summary = self.engine.account_summary()
        self.assertEqual(len(summary["positions"]), 3)
        self.assertEqual(summary["market_breakdown"]["SH"]["positions_count"], 1)
        self.assertEqual(summary["market_breakdown"]["HK"]["positions_count"], 1)
        self.assertEqual(summary["market_breakdown"]["US"]["positions_count"], 1)
        self.assertLess(summary["cash_base"], 45_000.0)
        self.assertGreater(summary["cash_base"], 40_000.0)
        self.assertAlmostEqual(
            summary["total_equity_base"],
            round(summary["cash_base"] + summary["market_value_base"], 2),
            places=2,
        )
        # 扣除交易费用与滑点后，总资产应略低于 100,000 CNY
        self.assertLess(summary["total_equity_base"], 100_000.0)
        self.assertGreater(summary["total_fees_base"], 0.0)

        # 重启恢复：新实例化一个 Engine 读取同一份 SQLite 文件
        restarted = paper_trading.PaperTradingEngine(
            self.home,
            fx_provider=_fixed_fx,
            today_fn=lambda: self.day,
        )
        after = restarted.account_summary()
        self.assertEqual(after["cash_base"], summary["cash_base"])
        self.assertEqual(len(after["positions"]), 3)
        self.assertEqual(len(restarted.list_orders()), 3)
        self.assertEqual(len(restarted.list_fills()), 3)
        self.assertGreaterEqual(len(restarted.list_cash_ledger()), 4)  # INIT + 3 BUY_DEBIT

    def test_market_rules_a_share_t1_and_lots_and_hk_us_t0(self):
        # A 股非 100 整数倍拒单
        with self.assertRaises(paper_trading.PaperOrderError) as ctx:
            self.engine.place_order(symbol="SH.601318", side="BUY", qty=50, price=50.0)
        self.assertEqual(ctx.exception.code, "paper/invalid-lot")

        # 港股小米 200 股/手校验
        with self.assertRaises(paper_trading.PaperOrderError) as ctx:
            self.engine.place_order(symbol="HK.01810", side="BUY", qty=100, price=25.0)
        self.assertEqual(ctx.exception.code, "paper/invalid-lot")

        # A 股当日买入后触发 T+1 卖出限制
        self.engine.place_order(symbol="SH.601318", side="BUY", qty=200, price=50.0)
        with self.assertRaises(paper_trading.PaperOrderError) as ctx:
            self.engine.place_order(symbol="SH.601318", side="SELL", qty=100, price=52.0)
        self.assertEqual(ctx.exception.code, "paper/t1-restricted")

        # 次日 T+1 解锁可卖并正确记录已实现盈亏
        self.day = "2026-12-21"
        sell_res = self.engine.place_order(symbol="SH.601318", side="SELL", qty=200, price=55.0)
        self.assertEqual(sell_res["order"]["status"], "filled")
        self.assertGreater(sell_res["fill"]["realized_pnl_base"], 800.0)

        # 美股 1 股起买 + T+0 同日可卖
        self.engine.place_order(symbol="US.AAPL", side="BUY", qty=1, price=200.0)
        sell_us = self.engine.place_order(symbol="US.AAPL", side="SELL", qty=1, price=210.0)
        self.assertEqual(sell_us["order"]["status"], "filled")

        # 港股 T+0 同日可卖
        self.engine.place_order(symbol="HK.00700", side="BUY", qty=100, price=350.0)
        sell_hk = self.engine.place_order(symbol="HK.00700", side="SELL", qty=100, price=355.0)
        self.assertEqual(sell_hk["order"]["status"], "filled")

    def test_limit_order_rest_and_cancel_and_insufficient_cash(self):
        # 挂限价买单（限价低于现价，暂不成交但冻结资金）
        res = self.engine.place_order(
            symbol="US.MSFT", side="BUY", qty=10, price=380.0, market_price=420.0, order_type="LIMIT"
        )
        self.assertEqual(res["order"]["status"], "submitted")
        self.assertGreater(res["account"]["reserved_cash_base"], 25_000.0)

        # 撤单释放冻结资金
        canceled = self.engine.cancel_order(res["order"]["order_id"])
        self.assertEqual(canceled["order"]["status"], "cancelled")
        self.assertEqual(canceled["account"]["reserved_cash_base"], 0.0)

        # 超过共享 100k CNY 现金的跨市场大单必须拒绝
        with self.assertRaises(paper_trading.PaperOrderError) as ctx:
            self.engine.place_order(symbol="US.NVDA", side="BUY", qty=200, price=120.0)
        self.assertEqual(ctx.exception.code, "paper/insufficient-cash")


class PaperAutoTradeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.engine = paper_trading.PaperTradingEngine(
            self.home,
            fx_provider=_fixed_fx,
            today_fn=lambda: "2026-12-20",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_auto_trade_idempotency_and_strategy_and_brain_hooks(self):
        # 1) 策略流水线提案自动交易（跨市场）
        run_summary = {
            "asOf": "2026-12-20T09:30:00Z",
            "proposals": [
                {"ticker": "SH.601318", "action": "增持", "targetWeightPct": 15.0, "price": 50.0, "basis": "动量领先"},
                {"ticker": "US.AAPL", "action": "增持", "targetWeightPct": 15.0, "price": 200.0, "basis": "因子z高"},
            ],
        }
        out1 = paper_autotrade.process_strategy_proposals(self.home, run_summary, engine=self.engine)
        self.assertEqual(out1["counts"]["executed"], 2)

        # 重复提交同一轮策略提案 → 幂等去重，零重复下单
        out2 = paper_autotrade.process_strategy_proposals(self.home, run_summary, engine=self.engine)
        self.assertEqual(out2["counts"]["executed"], 0)
        self.assertEqual(out2["counts"]["duplicate_skipped"], 2)

        # 2) Pi 单大脑结构化决策自动交易
        dossier = {"dossier_id": "dos-test-001", "ticker": "HK.01810", "market": "HK"}
        structured = {"rating": "strong_buy", "entry_price": 25.0, "thesis": "基本面与资金共振"}
        brain_out = paper_autotrade.process_brain_decision(self.home, dossier, structured, engine=self.engine)
        self.assertEqual(brain_out["counts"]["executed"], 1)

        summary = self.engine.account_summary()
        self.assertEqual(len(summary["positions"]), 3)  # SH + US + HK 同时建仓
        self.assertEqual(summary["counts"]["auto_executed"], 3)

    def test_auto_trade_toggle_and_kill_switch_and_scan(self):
        # 关闭自动交易开关后，机会只记录 skipped 不下单
        self.engine.update_config({"auto_trade_enabled": False})
        res = paper_autotrade.execute_opportunities(
            self.home,
            [{"source_kind": "factor_signal", "opportunity_id": "sig-off-1", "symbol": "US.AAPL", "action": "BUY", "price": 200.0}],
            engine=self.engine,
        )
        self.assertEqual(res["counts"]["skipped"], 1)
        self.assertEqual(res["counts"]["executed"], 0)

        # 重新开启自动交易，测试扫描器自动发现并成交
        self.engine.update_config({"auto_trade_enabled": True})
        # 带健康回踩的上升趋势（MA5 > MA20, MOM20 > 1%, RSI14 ≈ 57 未超买）
        closes = [100, 102, 100.5, 102.5, 101, 103, 101.5, 103.5, 102, 104, 102.5, 104.5,
                  103, 105, 103.5, 105.5, 104, 106, 104.5, 106.5, 105, 107, 105.5, 107.5, 108]
        rising_us = [{"t": f"2026-11-{i+1:02d}", "c": float(c)} for i, c in enumerate(closes)]
        rising_hk = [{"t": f"2026-11-{i+1:02d}", "c": round(float(c) * 0.25, 2)} for i, c in enumerate(closes)]
        scan = paper_autotrade.scan_and_execute_opportunities(
            self.home,
            tickers=["US.NVDA", "HK.01810"],
            engine=self.engine,
            bars_provider=lambda sym: rising_us if sym.startswith("US.") else rising_hk,
        )
        self.assertEqual(scan["discovered_count"], 2)
        self.assertEqual(scan["auto_trade"]["counts"]["executed"], 2)

        # Kill switch 生效时阻止自动交易
        (self.home / "trading-kill").write_text("stop", encoding="utf-8")
        res_kill = paper_autotrade.execute_opportunities(
            self.home,
            [{"source_kind": "factor_signal", "opportunity_id": "sig-kill-1", "symbol": "US.MSFT", "action": "BUY", "price": 400.0}],
            engine=self.engine,
        )
        self.assertEqual(res_kill["counts"]["skipped"], 1)
        self.assertIn("kill switch", res_kill["executions"][0]["reason"])


class LiveRemovalAndHttpIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        os.environ["QUANT_PAPER_FX_OFFLINE"] = "1"

    def tearDown(self):
        os.environ.pop("QUANT_PAPER_FX_OFFLINE", None)
        self.tmp.cleanup()

    def test_live_mode_and_futu_order_placement_removed(self):
        # 默认 broker 必为 LocalPaperBroker
        broker = trading.default_broker(self.home)
        self.assertIsInstance(broker, trading.LocalPaperBroker)

        # store_access 严禁切换到 live
        with self.assertRaises(store_access.WorkbenchError):
            store_access.switch_mode(self.home, mode="live", expected_mode="sim", confirmation="确认实盘")

        # LocalPaperBroker 拒绝任何 live 模式调用
        with self.assertRaises(trading.BrokerUnavailable):
            broker.place({"symbol": "US.AAPL", "side": "BUY", "qty": 1, "price": 200.0}, mode="live")

    def test_v3_paper_http_endpoints_end_to_end(self):
        app = app_module.create_app(
            home=str(self.home),
            scheduler=_DummyScheduler(),
            push=_DummyPush(),
        )

        async def scenario():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # 1) 初始账户 100,000 CNY
                r = await client.get("/api/v3/paper/account")
                self.assertEqual(r.status_code, 200)
                acct = r.json()
                self.assertTrue(acct["ok"])
                self.assertEqual(acct["initial_capital"], 100_000.0)
                self.assertEqual(acct["cash_base"], 100_000.0)

                # 2) 跨市场买入 A股 + 港股 + 美股
                for payload in (
                    {"symbol": "SH.601318", "side": "BUY", "qty": 100, "price": 50.0, "order_type": "MARKET"},
                    {"symbol": "HK.01810", "side": "BUY", "qty": 200, "price": 25.0, "order_type": "MARKET"},
                    {"symbol": "US.AAPL", "side": "BUY", "qty": 5, "price": 200.0, "order_type": "MARKET"},
                ):
                    ord_r = await client.post("/api/v3/paper/order", json=payload)
                    self.assertEqual(ord_r.status_code, 200)
                    body = ord_r.json()
                    self.assertTrue(body["ok"], body)
                    self.assertEqual(body["order"]["status"], "filled")

                # 3) 通过机会接口自动执行 + 幂等验证
                opp = {
                    "source_kind": "research_proposal",
                    "opportunity_id": "http-opp-1",
                    "symbol": "US.MSFT",
                    "action": "BUY",
                    "price": 400.0,
                    "reason": "集成测试机会",
                }
                op1 = (await client.post("/api/v3/paper/opportunity", json=opp)).json()
                self.assertEqual(op1["counts"]["executed"], 1)
                op2 = (await client.post("/api/v3/paper/opportunity", json=opp)).json()
                self.assertEqual(op2["counts"]["duplicate_skipped"], 1)

                # 4) 检查 overview / execution / settings / switch-mode(live rejected)
                ov = (await client.get("/api/v3/overview")).json()
                self.assertTrue(ov["ok"])
                self.assertEqual(ov["trading_engine"], "local_paper_sqlite")
                self.assertEqual(len(ov["paper_account"]["positions"]), 4)

                ex = (await client.get("/api/v3/execution")).json()
                self.assertTrue(ex["ok"])
                self.assertGreaterEqual(len(ex["auto_trades"]), 1)

                sw = (await client.post("/api/wb/switch-mode", json={
                    "mode": "live", "expected_mode": "sim", "confirmation": "确认实盘",
                })).json()
                self.assertFalse(sw["ok"])
                self.assertIn("已移除实盘", sw["error"]["message"])

                # 5) 重置账户回 100,000 CNY
                rst = (await client.post("/api/v3/paper/reset", json={"initial_capital": 100000})).json()
                self.assertTrue(rst["ok"])
                self.assertEqual(rst["cash_base"], 100_000.0)
                self.assertEqual(len(rst["positions"]), 0)

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
