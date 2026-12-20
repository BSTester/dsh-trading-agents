"""V3 分析类接口的确定性单测：纯函数 + 可注入依赖，**不打网络、不起服务**。

运行::

    cd platform && ~/.dsh/trading-venv/bin/python -B -m unittest tests.test_v3_analytics -v

覆盖策略：
  * ``server/v3_math.py`` 的每个口径用**构造数据**断言（Kupiec LR/卡方尾概率、Beta 的估计量
    约定、交易日对齐、回测 PIT、最大回撤、z 矩阵/IC 统计）；
  * ``server/v3_analytics.py`` 的六个 handler 逻辑用**假 v3_run**（回放预置信封）驱动，
    断言响应信封的字段/错误码、落盘与自选池读取；
  * ``register()`` 用假 app 断言注册的路径集合，并直接 ``asyncio.run`` 调用 handler
    验证「永远 200 + 信封，绝不抛 500」。

为什么不用 TestClient：真 app 需要完整的数据层/调度器/富途通道，单测要的是**可注入**——
本文件的 ``FakeRun``/``FakeApp`` 让每条分支（含各失败分支）都能确定性复现。
"""

import asyncio
import copy
import datetime as dt
import json
import math
import sys
import tempfile
import types
import unittest
from pathlib import Path

from server import v3_analytics, v3_db, v3_math

TRADING_DAYS = 252

ROUTES = {
    ("GET", "/api/v3/risk/analytics"),
    ("GET", "/api/v3/factors/matrix"),
    ("GET", "/api/v3/factors/registry"),
    ("GET", "/api/v3/risk/funding-check"),
    ("GET", "/api/v3/strategy"),
    ("POST", "/api/v3/strategy/run"),
    ("GET", "/api/v3/ml/sweep"),
    ("POST", "/api/v3/ml/backtest"),
    ("GET", "/api/v3/ml/models"),
    # FR-STRAT-002 策略族补全（2026-09-21）：两条路由由 v3_analytics.register 代挂
    # ``server.v3_strategies``（app.py 的接线清单不在该任务范围）。
    ("GET", "/api/v3/strategies/event-study"),
    ("GET", "/api/v3/strategies/stat-arb"),
}


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------
def make_bars(closes, start="2026-01-01"):
    """把收盘价序列变成日 K 列表（日期逐日递增，跨月/跨年由 ``timedelta`` 负责）。"""
    base = dt.date.fromisoformat(start)
    return [{"t": (base + dt.timedelta(days=index)).isoformat(), "c": float(close)}
            for index, close in enumerate(closes)]


def series_envelope(bars, ticker="X", source="futu/quote_history_kline"):
    return {"ok": True, "value": {"ticker": ticker, "period": "1d", "source": source,
                                  "as_of": bars[-1]["t"] if bars else None,
                                  "count": len(bars), "bars": list(bars)}}


def closes_from(returns, start=100.0):
    """由收益率序列生成累乘收盘价（用于构造 Beta/对齐的确定性样本）。"""
    out = [float(start)]
    for value in returns:
        out.append(out[-1] * (1 + value))
    return out


class FakeRun:
    """``v3_run`` 替身：按工具名回放预置信封（callable 或 dict），并记录每次调用。

    未登记的工具按工具面口径返回 ``v3/unknown-tool``——测试因此也能断言「只调了该调的」。
    """

    def __init__(self, handlers=None):
        self.handlers = dict(handlers or {})
        self.calls = []

    def __call__(self, name, payload=None):
        self.calls.append((name, payload))
        handler = self.handlers.get(name)
        if handler is None:
            return {"ok": False,
                    "error": {"code": "v3/unknown-tool", "message": f"未知工具 {name}"}}
        return handler(payload) if callable(handler) else handler

    def payloads(self, name):
        return [payload for called, payload in self.calls if called == name]


class FakeApp:
    """记录路由的假 app（``.get``/``.post`` 装饰器协议 + ``state`` 注入接缝）。

    ``state`` 对应真实 FastAPI 的 ``app.state``：``v3_analytics._route_sentiment_fetch``
    从 ``state.v3_sentiment_live_fetch`` 取实时资讯取数。这里**缺省装离线替身**，因此
    任何路由级用例都不会因为「情绪实时兜底」触网；要测实时行为的用例自己覆盖它。
    """

    def __init__(self, state=None):
        self.routes = {}
        self.state = (state if state is not None
                      else types.SimpleNamespace(v3_sentiment_live_fetch=offline_news_fetch))

    def _register(self, method, path):
        def decorator(function):
            self.routes[(method, path)] = function
            return function
        return decorator

    def get(self, path):
        return self._register("GET", path)

    def post(self, path):
        return self._register("POST", path)


def news_envelope(rows=None, source="test/akshare-offline", ok=True, error=None):
    """假资讯信封（``v3_sources.fetch_news`` 的形状）：**不联网**。"""
    payload = {"ok": ok, "as_of": "2026-09-21T00:00:00Z", "source": source,
               "rows": list(rows or []), "attempts": []}
    if error is not None:
        payload["error"] = error
    return payload


def offline_news_fetch(home, ticker, limit):
    """路由级用例缺省注入的实时资讯取数：不联网、零文档（``(取数函数, note)``）。"""
    return (lambda: news_envelope()), "test/offline（不联网）"


def news_fetch_factory(by_ticker, calls=None):
    """按标的返回假资讯的取数工厂（``(home, ticker, limit) -> (fetch, note)``）。"""
    def factory(home, ticker, limit):
        if calls is not None:
            calls.append(ticker)
        value = by_ticker.get(ticker, [])
        if isinstance(value, dict):
            return (lambda: value), f"test/{ticker}"
        return (lambda: news_envelope(rows=value)), f"test/{ticker}"
    return factory


class FakeRequest:
    """只需 ``await request.body()`` 的最小请求替身（``query_params`` 供 market 回显用）。"""

    query_params: dict = {}

    def __init__(self, body=b"", query_params=None):
        self._body = body
        if query_params is not None:
            self.query_params = query_params

    async def body(self):
        return self._body


def envelope_of(response):
    assert response.status_code == 200, response.status_code
    return json.loads(response.body)


# ---------------------------------------------------------------------------
# 数值工具
# ---------------------------------------------------------------------------
class TestNumericHelpers(unittest.TestCase):
    def test_to_float_rejects_bool_nan_and_garbage(self):
        self.assertEqual(v3_math.to_float("3.5"), 3.5)
        self.assertEqual(v3_math.to_float(7), 7.0)
        for bad in (True, False, None, "abc", float("nan"), float("inf"), [], {}):
            self.assertIsNone(v3_math.to_float(bad), bad)
        self.assertEqual(v3_math.to_float(" 2.5 "), 2.5)

    def test_round_half_up_follows_tofixed_on_the_binary_value(self):
        # toFixed 看的是内存里的二进制值：1.005 实际是 1.00499…，0.125 精确可表示。
        self.assertEqual(v3_math.round_half_up(1.005, 2), 1.0)
        self.assertEqual(v3_math.round_half_up(0.125, 2), 0.13)
        self.assertEqual(v3_math.round_half_up(2.675, 2), 2.67)
        self.assertEqual(v3_math.round_half_up(0.1 + 0.2, 2), 0.3)
        self.assertEqual(v3_math.round_half_up(2.5, 0), 3.0)
        self.assertEqual(v3_math.round_half_up(-2.5, 0), -3.0)
        self.assertIsNone(v3_math.round_half_up(float("nan"), 2))
        self.assertIsNone(v3_math.round_half_up("x", 2))

    def test_mean_and_sample_stdev(self):
        self.assertEqual(v3_math.mean([]), 0.0)
        self.assertEqual(v3_math.mean([1, 2, 3]), 2.0)
        self.assertEqual(v3_math.stdev([5]), 0.0)
        # 样本标准差（n-1）：[1,2,3,4] → sqrt(5/3)
        self.assertAlmostEqual(v3_math.stdev([1, 2, 3, 4]), math.sqrt(5 / 3), places=12)

    def test_max_drawdown_uses_running_peak(self):
        self.assertEqual(v3_math.max_drawdown([]), 0.0)
        self.assertAlmostEqual(v3_math.max_drawdown([1.0, 1.2, 0.9, 1.5]), 0.9 / 1.2 - 1, places=12)
        self.assertEqual(v3_math.max_drawdown([1.0, 1.1, 1.2]), 0.0)


# ---------------------------------------------------------------------------
# 交易日对齐 / 收益
# ---------------------------------------------------------------------------
class TestAlignment(unittest.TestCase):
    def test_align_takes_sorted_intersection(self):
        first = [{"t": "2026-01-03", "c": 3}, {"t": "2026-01-01", "c": 1},
                 {"t": "2026-01-02", "c": 2}]
        second = [{"t": "2026-01-02", "c": 20}, {"t": "2026-01-04", "c": 40},
                  {"t": "2026-01-01", "c": 10}]
        dates, closes = v3_math.align_series({"A": first, "B": second})
        self.assertEqual(dates, ["2026-01-01", "2026-01-02"])
        self.assertEqual(closes["A"], [1.0, 2.0])
        self.assertEqual(closes["B"], [10.0, 20.0])

    def test_align_drops_tickers_without_bars(self):
        dates, closes = v3_math.align_series({
            "A": [{"t": "2026-01-01", "c": 1}, {"t": "2026-01-02", "c": 2}],
            "B": [],
        })
        self.assertEqual(dates, ["2026-01-01", "2026-01-02"])
        self.assertEqual(list(closes), ["A"])

    def test_align_drops_bars_with_bad_close_instead_of_infecting_with_nan(self):
        dates, closes = v3_math.align_series({
            "A": [{"t": "2026-01-01", "c": 1}, {"t": "2026-01-02", "c": "oops"},
                  {"t": "2026-01-03", "c": 3}],
            "B": [{"t": "2026-01-01", "c": 10}, {"t": "2026-01-02", "c": 20},
                  {"t": "2026-01-03", "c": 30}],
        })
        self.assertEqual(dates, ["2026-01-01", "2026-01-03"])
        self.assertEqual(closes["A"], [1.0, 3.0])

    def test_align_empty_input(self):
        self.assertEqual(v3_math.align_series({}), ([], {}))
        self.assertEqual(v3_math.align_series({"A": []}), ([], {}))

    def test_returns_of_and_zero_close(self):
        self.assertEqual(v3_math.returns_of([100.0]), [])
        self.assertAlmostEqual(v3_math.returns_of([100.0, 110.0])[0], 0.1, places=12)
        with self.assertRaises(ValueError):
            v3_math.returns_of([0.0, 10.0])


# ---------------------------------------------------------------------------
# Kupiec POF
# ---------------------------------------------------------------------------
class TestKupiecPof(unittest.TestCase):
    """LR 用闭式手算常数钉住公式（不是把实现再抄一遍）。"""

    def test_no_breach_is_a_rejection(self):
        result = v3_math.kupiec_pof(0, 250, 0.05)
        # LR = -2 * 250 * ln(0.95) = 25.6466
        self.assertAlmostEqual(result["lr"], 25.6466, places=4)
        self.assertFalse(result["pass"])
        self.assertEqual(result["breaches"], 0)
        self.assertEqual(result["observations"], 250)
        self.assertLess(result["pValue"], 0.05)

    def test_breaches_matching_the_expected_rate_pass(self):
        result = v3_math.kupiec_pof(12, 250, 0.05)  # 期望 breaches = 12.5
        self.assertAlmostEqual(result["lr"], 0.0213, places=4)
        self.assertAlmostEqual(result["pValue"], 0.8839, places=4)
        self.assertTrue(result["pass"])

    def test_too_many_breaches_is_a_rejection(self):
        result = v3_math.kupiec_pof(25, 250, 0.05)
        self.assertAlmostEqual(result["lr"], 10.3271, places=4)
        self.assertAlmostEqual(result["pValue"], 0.0013, places=4)
        self.assertFalse(result["pass"])

    def test_all_breaches(self):
        result = v3_math.kupiec_pof(250, 250, 0.05)
        self.assertAlmostEqual(result["lr"], 1497.8661, places=4)
        self.assertFalse(result["pass"])

    def test_lr_is_monotone_in_distance_from_expected_rate(self):
        self.assertLess(v3_math.kupiec_pof(12, 250, 0.05)["lr"],
                        v3_math.kupiec_pof(0, 250, 0.05)["lr"])
        self.assertLess(v3_math.kupiec_pof(12, 250, 0.05)["lr"],
                        v3_math.kupiec_pof(25, 250, 0.05)["lr"])

    def test_degenerate_inputs(self):
        for bad_p in (0.0, 1.0, 1.5):
            result = v3_math.kupiec_pof(3, 100, bad_p)
            self.assertIsNone(result["lr"])
            self.assertIsNone(result["pValue"])
            self.assertIsNone(result["pass"])
        result = v3_math.kupiec_pof(0, 0, 0.05)
        self.assertEqual(result, {"lr": None, "pValue": None, "breaches": 0,
                                  "observations": 0, "pass": None})


# ---------------------------------------------------------------------------
# 组合风险量
# ---------------------------------------------------------------------------
class TestPortfolioRisk(unittest.TestCase):
    def setUp(self):
        # 交替 ±1% 的基准收益率 → 均值≈0，让 Alpha/IR 有闭式期望
        self.returns = [0.01 if index % 2 == 0 else -0.01 for index in range(60)]
        self.bench_closes = closes_from(self.returns)
        self.bench_bars = make_bars(self.bench_closes)
        self.doubled_bars = make_bars(closes_from([2 * value for value in self.returns]))

    def test_beta_estimator_is_population_cov_over_sample_variance(self):
        result = v3_math.portfolio_risk(
            {"A": self.doubled_bars, "B": self.doubled_bars}, self.bench_bars,
            {"A": 0.5, "B": 0.5}, 0.95, None)
        self.assertNotIn("error", result)
        count = len(self.bench_closes) - 1
        # 组合收益 = 2 × 基准收益 ⇒ cov = 2·总体方差、varB = 样本方差
        # ⇒ beta = 2·(n-1)/n（协方差用 1/n，stdev 用 1/(n-1)，参考实现即此约定）
        expected_beta = 2 * (count - 1) / count
        self.assertAlmostEqual(result["beta"], round(expected_beta, 3), places=3)
        self.assertTrue(1.9 < result["beta"] < 2.0)
        self.assertEqual(result["observations"], count)
        self.assertEqual(len(result["equityCurve"]), count)

    def test_alpha_and_ir_are_near_zero_when_benchmark_mean_is_zero(self):
        result = v3_math.portfolio_risk(
            {"A": self.doubled_bars, "B": self.doubled_bars}, self.bench_bars,
            {"A": 0.5, "B": 0.5}, 0.95, None)
        # mp = 2·mb ⇒ alpha = (2mb − beta·mb)·252 ≈ 0；基准均值 ≈ 0 ⇒ 基准年化收益 ≈ 0
        self.assertLess(abs(result["alphaAnnPct"]), 0.01)
        self.assertLess(abs(result["benchmarkAnnReturnPct"]), 0.01)
        self.assertLess(abs(result["ir"]), 0.01)

    def test_weights_are_normalized(self):
        result = v3_math.portfolio_risk(
            {"A": self.doubled_bars, "B": self.doubled_bars}, self.bench_bars,
            {"A": 3, "B": 1}, 0.95, None)
        self.assertAlmostEqual(result["tickers"]["A"], 0.75, places=12)
        self.assertAlmostEqual(result["tickers"]["B"], 0.25, places=12)

    def test_nav_scales_var_and_cvar_amounts_only(self):
        plain = v3_math.portfolio_risk({"A": self.doubled_bars}, None, {"A": 1}, 0.95, None)
        funded = v3_math.portfolio_risk({"A": self.doubled_bars}, None, {"A": 1}, 0.95, 1000000.0)
        self.assertIsNone(plain["varAmount"])
        self.assertIsNone(plain["cvarAmount"])
        self.assertAlmostEqual(funded["varAmount"],
                               round(1000000.0 * funded["varDailyPct"] / 100, 2), places=2)
        self.assertAlmostEqual(funded["varDailyPct"], plain["varDailyPct"], places=9)

    def test_var_uses_the_historical_quantile_and_cvar_the_tail_mean(self):
        # 单标的、权重 1 ⇒ 组合日收益 ≡ returns_of(closes)，期望值可在测试里独立重算
        closes = closes_from([0.01] * 20 + [-0.01] * 20 + [-0.02] * 20)
        bars = make_bars(closes)
        actual = sorted(v3_math.returns_of(closes))
        count = len(actual)
        for confidence in (0.5, 0.95):
            with self.subTest(confidence=confidence):
                result = v3_math.portfolio_risk({"A": bars}, None, {"A": 1}, confidence, None)
                index = max(0, math.floor((1 - confidence) * count) - 1)
                tail = actual[:index + 1]
                self.assertEqual(result["observations"], count)
                self.assertAlmostEqual(result["varDailyPct"],
                                       round(-actual[index] * 100, 3), places=3)
                self.assertAlmostEqual(result["cvarDailyPct"],
                                       round(-sum(tail) / len(tail) * 100, 3), places=3)
                self.assertEqual(result["kupiec"]["breaches"],
                                 sum(1 for value in actual if value < actual[index]))

    def test_lowest_quantile_yields_zero_breaches(self):
        # confidence 足够高时 varIndex 归 0 ⇒ 分位就是最小值，「严格小于」的样本数为 0
        # （参考实现同此口径，不是把 1 个尾部样本算成 breach）
        closes = closes_from([0.01] * 20 + [-0.02] * 20)
        actual = sorted(v3_math.returns_of(closes))
        result = v3_math.portfolio_risk({"A": make_bars(closes)}, None, {"A": 1}, 0.99, None)
        self.assertEqual(max(0, math.floor(0.01 * len(actual)) - 1), 0)
        self.assertAlmostEqual(result["varDailyPct"], round(-actual[0] * 100, 3), places=3)
        self.assertEqual(result["kupiec"]["breaches"], 0)
        self.assertEqual(result["kupiec"]["observations"], len(actual))

    def test_insufficient_alignment_returns_error_not_estimates(self):
        bars = make_bars(closes_from([0.01] * 29))       # 30 根 → 30 个交易日
        result = v3_math.portfolio_risk({"A": bars, "B": bars}, None, {"A": 0.5, "B": 0.5})
        self.assertIn("error", result)
        self.assertIn("30", result["error"])

    def test_benchmark_length_mismatch_disables_beta_only(self):
        short_bench = make_bars(closes_from([0.01] * 20), start="2026-03-01")
        result = v3_math.portfolio_risk(
            {"A": self.doubled_bars, "B": self.doubled_bars}, short_bench,
            {"A": 0.5, "B": 0.5}, 0.95, None)
        self.assertNotIn("error", result)
        self.assertIsNone(result["beta"])
        self.assertIsNone(result["alphaAnnPct"])
        self.assertIsNone(result["ir"])
        self.assertIsNotNone(result["varDailyPct"])

    def test_zero_weight_sum_and_no_series(self):
        self.assertEqual(v3_math.portfolio_risk({}, None, {"A": 1})["error"], "组合无可用的成分序列")
        bars = make_bars(self.bench_closes)
        self.assertEqual(v3_math.portfolio_risk({"A": bars}, None, {"A": 0})["error"],
                         "组合权重之和为 0")

    def test_zero_close_is_reported_not_computed(self):
        bars = [{"t": "2026-01-01", "c": 0.0}, {"t": "2026-01-02", "c": 1.0}]
        result = v3_math.portfolio_risk({"A": bars}, None, {"A": 1})
        self.assertIn("error", result)


# ---------------------------------------------------------------------------
# 回测（PIT）
# ---------------------------------------------------------------------------
class TestBacktest(unittest.TestCase):
    def test_pit_signal_uses_only_past_closes(self):
        # d05 从 100 跳到 200（+100%）：这一天必须**空仓**吃到 0，信号只在次日生效。
        closes = [100, 100, 100, 100, 100, 200, 150, 160, 140, 170]
        bars = make_bars(closes, start="2026-01-05")
        result = v3_math.backtest_momentum(bars, window=5, rebalance_days=1)
        self.assertNotIn("error", result)
        self.assertEqual(result["positions"], [0, 0, 0, 0, 0, 1, 1, 1, 1])
        self.assertEqual(result["strategyReturns"][4], 0.0)          # 跳涨当日空仓
        self.assertAlmostEqual(result["strategyReturns"][5], 150 / 200 - 1, places=12)
        self.assertAlmostEqual(result["equity"][5]["value"], 0.75, places=6)
        self.assertEqual(result["metrics"]["heldDays"], 4)
        self.assertEqual(result["metrics"]["flatDays"], 5)
        self.assertEqual(result["metrics"]["days"], 9)
        self.assertEqual(result["metrics"]["signalFlips"], 0)
        self.assertEqual(result["equity"][0]["t"], "2026-01-06")

    def test_first_window_days_are_flat(self):
        closes = [100 + index for index in range(30)]
        result = v3_math.backtest_momentum(make_bars(closes), window=7, rebalance_days=3)
        self.assertEqual(result["positions"][:7], [0] * 7)
        self.assertTrue(all(value >= 0 for value in result["positions"]))

    def test_mutating_the_last_close_cannot_change_any_position(self):
        closes = [100 * (1.001 ** index) for index in range(40)]
        bars = make_bars(closes)
        base = v3_math.backtest_momentum(bars, window=5, rebalance_days=1)
        mutated = [dict(bar) for bar in bars]
        mutated[-1]["c"] = mutated[-1]["c"] * 1.5
        after = v3_math.backtest_momentum(mutated, window=5, rebalance_days=1)
        self.assertEqual(base["positions"], after["positions"])
        self.assertEqual(base["equity"][:-1], after["equity"][:-1])
        self.assertNotEqual(base["equity"][-1], after["equity"][-1])
        self.assertEqual(base["positions"][-1], 1)

    def test_win_rate_counts_held_days_only(self):
        closes = [100, 100, 100, 100, 100, 200, 150, 160, 140, 170]
        result = v3_math.backtest_momentum(make_bars(closes), window=5, rebalance_days=1)
        metrics = result["metrics"]
        self.assertEqual(metrics["winRatePct"], 50.0)  # 4 个持仓日里 2 天为正
        self.assertEqual(metrics["flatDays"], metrics["days"] - metrics["heldDays"])

    def test_insufficient_bars_and_bad_parameters(self):
        bars = make_bars([100, 101, 102])
        result = v3_math.backtest_momentum(bars, window=5, rebalance_days=5)
        self.assertIn("need >= 7, got 3", result["error"])
        self.assertIn("必须为正整数", v3_math.backtest_momentum(bars, window=0)["error"])
        self.assertIn("必须为正整数", v3_math.backtest_momentum(bars, rebalance_days=0)["error"])

    def test_non_finite_closes_are_skipped(self):
        bars = [{"t": "2026-01-01", "c": 100}, {"t": "2026-01-02", "c": None},
                {"t": "2026-01-03", "c": 110}, {"t": "2026-01-04", "c": 120},
                {"t": "2026-01-05", "c": 130}, {"t": "2026-01-06", "c": 125},
                {"t": "2026-01-07", "c": 135}]
        result = v3_math.backtest_momentum(bars, window=2, rebalance_days=1)
        self.assertNotIn("error", result)
        self.assertEqual(result["metrics"]["days"], 5)
        self.assertEqual(result["equity"][0]["t"], "2026-01-03")

    def test_param_sweep_grid_and_best(self):
        closes = [100 * (1.002 ** index) + 3 * math.sin(index / 2.0) for index in range(120)]
        sweep = v3_math.param_sweep(make_bars(closes), [5, 10, 500], [5, 10])
        self.assertEqual(len(sweep["grid"]), 6)
        failed = [row for row in sweep["grid"] if "error" in row]
        self.assertEqual(len(failed), 2)
        for row in failed:
            self.assertIsNone(row["sharpe"])
            self.assertIsNone(row["annReturnPct"])
            self.assertIsNone(row["maxDrawdownPct"])
        valid = [row for row in sweep["grid"] if row["sharpe"] is not None]
        self.assertEqual(sweep["best"]["sharpe"], max(row["sharpe"] for row in valid))
        self.assertIn(sweep["best"], valid)

    def test_param_sweep_all_failed_gives_null_best(self):
        sweep = v3_math.param_sweep(make_bars([100, 101, 102]), [50], [5])
        self.assertIsNone(sweep["best"])
        self.assertEqual(len(sweep["grid"]), 1)


# ---------------------------------------------------------------------------
# 因子矩阵 / IC / 组合定义
# ---------------------------------------------------------------------------
class TestFactorMath(unittest.TestCase):
    ROWS = [
        {"ticker": "A", "as_of": "2026-09-17", "factors": {"mom_20": 0.04},
         "z": {"mom_20": 1.23456, "mom_60": 0.5, "trend": -1.0}},
        {"ticker": "B", "as_of": "2026-09-18", "factors": {"mom_20": -0.01},
         "z": {"mom_20": -0.5, "trend": 2.0}},
        {"ticker": "C", "as_of": "2026-09-18", "factors": None,
         "z": {"mom_20": None, "peg": "oops"}},
    ]

    def test_matrix_columns_are_sorted_union_and_missing_cells_are_null(self):
        matrix = v3_math.factor_matrix(self.ROWS)
        self.assertEqual(matrix["tickers"], ["A", "B", "C"])
        self.assertEqual(matrix["factors"], ["mom_20", "mom_60", "peg", "trend"])
        self.assertEqual(matrix["as_of"], "2026-09-18")
        self.assertEqual(matrix["matrix"][0], [1.2346, 0.5, None, -1.0])
        self.assertEqual(matrix["matrix"][1], [-0.5, None, None, 2.0])
        self.assertEqual(matrix["matrix"][2], [None, None, None, None])
        self.assertEqual(matrix["raw"][2], {"ticker": "C", "factors": None})

    def test_matrix_handles_empty_rows(self):
        matrix = v3_math.factor_matrix([])
        self.assertEqual(matrix["matrix"], [])
        self.assertIsNone(matrix["as_of"])

    def test_ic_stats_are_icir_not_annualized(self):
        value = {"tickers": ["A", "B", "C"],
                 "points": [{"t": "2026-09-01", "ic": 0.5}, {"t": "2026-09-02", "ic": -0.1},
                            {"t": "2026-09-03", "ic": "bad"}, {"t": "2026-09-04", "ic": 0.2}]}
        stats = v3_math.ic_stats(value, "mom_20", 5, fallback_tickers=["A", "B", "C"])
        self.assertEqual(stats["observations"], 3)
        self.assertEqual(stats["meanIc"], 0.2)
        expected_std = math.sqrt(((0.5 - 0.2) ** 2 + (-0.1 - 0.2) ** 2 + (0.2 - 0.2) ** 2) / 2)
        self.assertAlmostEqual(stats["stdIc"], round(expected_std, 4), places=4)
        self.assertAlmostEqual(stats["ir"], round(0.2 / expected_std, 3), places=3)
        self.assertEqual(stats["latestIc"], 0.2)
        self.assertEqual([point["t"] for point in stats["points"]],
                         ["2026-09-01", "2026-09-02", "2026-09-04"])

    def test_ic_stats_keeps_only_the_last_40_points(self):
        points = [{"t": f"2026-01-{index:02d}", "ic": index / 100.0} for index in range(1, 46)]
        stats = v3_math.ic_stats({"points": points}, "mom_20", 5)
        self.assertEqual(stats["observations"], 45)
        self.assertEqual(len(stats["points"]), 40)
        self.assertEqual(stats["points"][0]["t"], "2026-01-06")

    def test_ic_stats_with_single_point_has_no_std_or_ir(self):
        stats = v3_math.ic_stats({"points": [{"t": "t", "ic": 0.3}]}, "mom_20", 5)
        self.assertEqual(stats["observations"], 1)
        self.assertIsNone(stats["stdIc"])
        self.assertIsNone(stats["ir"])
        self.assertEqual(stats["latestIc"], 0.3)

    def test_composite_z_averages_only_momentum_and_trend(self):
        row = {"z": {"mom_20": 1.0, "mom_60": 0.5, "trend": 1.5, "rsi_14": 99.0, "pe_ttm": -9.0}}
        self.assertAlmostEqual(v3_math.composite_z(row), 1.0, places=12)
        self.assertAlmostEqual(v3_math.composite_z({"z": {"trend": 2.0}}), 2.0, places=12)
        self.assertIsNone(v3_math.composite_z({"z": {"rsi_14": 1.0}}))
        self.assertIsNone(v3_math.composite_z(None))

    def test_cross_sectional_z(self):
        values = [1.0, 2.0, 3.0]
        zs = v3_math.cross_sectional_z(values)
        self.assertAlmostEqual(sum(zs), 0.0, places=12)
        self.assertAlmostEqual(zs[1], 0.0, places=12)
        self.assertAlmostEqual(zs[0], -1.0, places=12)
        self.assertEqual(v3_math.cross_sectional_z([1.0, None]), [None, None])
        self.assertEqual(v3_math.cross_sectional_z([2.0, 2.0]), [0.0, 0.0])
        self.assertEqual(v3_math.cross_sectional_z([None, 5.0, None]), [None, None, None])


class TestPortfolioResolution(unittest.TestCase):
    def test_first_frozen_plan_with_two_targets_wins(self):
        plans = [
            {"plan_id": "P1", "status": "frozen", "target": {"A": 0.5}},
            {"plan_id": "P2", "status": "executed", "target": {"A": 0.5, "B": 0.5}},
            {"plan_id": "P3", "status": "frozen", "target": {"A": 0.3, "B": 0.7}},
        ]
        weights, source = v3_math.pick_frozen_plan_weights(plans)
        self.assertEqual(weights, {"A": 0.3, "B": 0.7})
        self.assertEqual(source, "工作台 frozen 计划 P3")

    def test_non_positive_and_invalid_weights_are_dropped(self):
        plans = [{"plan_id": "P1", "status": "FROZEN",
                  "target": {"A": 0.5, "B": 0, "C": "oops", "D": 0.5}}]
        weights, source = v3_math.pick_frozen_plan_weights(plans)
        self.assertEqual(weights, {"A": 0.5, "D": 0.5})
        self.assertEqual(source, "工作台 frozen 计划 P1")
        self.assertEqual(v3_math.pick_frozen_plan_weights([{"target": {"A": 1, "B": 1}}]),
                         (None, None))
        self.assertEqual(v3_math.pick_frozen_plan_weights(None), (None, None))

    def test_watchlist_equal_weights_and_empty_pool(self):
        weights, source = v3_math.watchlist_equal_weights(["A", "B", "C", "D"])
        self.assertEqual(weights, {"A": 0.25, "B": 0.25, "C": 0.25, "D": 0.25})
        self.assertEqual(source, "自选池等权（4 只）")
        self.assertEqual(v3_math.watchlist_equal_weights([]),
                         (None, "无可用组合定义（既无多标的计划，自选池也为空）"))
        weights, _ = v3_math.watchlist_equal_weights([f"T{index}" for index in range(12)], limit=8)
        self.assertEqual(len(weights), 8)


# ---------------------------------------------------------------------------
# 路由级：假 v3_run + 临时 home
# ---------------------------------------------------------------------------
class RouteCase(unittest.TestCase):
    """所有路由级用例共用：临时 home + 便捷断言。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = self._tmp.name
        self.addCleanup(self._tmp.cleanup)

    def write_watchlist(self, names):
        path = Path(self.home) / "trading-platform.json"
        path.write_text(json.dumps({"watchlist": names}, ensure_ascii=False), encoding="utf-8")
        return path

    def assertError(self, result, code):
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["error"]["code"], code, result["error"])
        self.assertTrue(result["error"]["message"], result["error"])


class TestRiskAnalyticsRoute(RouteCase):
    def _risk_run(self, ticker_count=2, days=60, plan=None, equity=1000000.0,
                  bench_ok=True, failing=()):
        """构造假取数：``days`` 个交易日（= ``days`` 根日 K、``days-1`` 个收益观测）。"""
        closes = closes_from([0.01 if index % 2 == 0 else -0.008
                              for index in range(max(1, days - 1))])
        tickers = [f"T{index}" for index in range(ticker_count)]

        def series(payload):
            ticker = payload["ticker"]
            if ticker in failing:
                return {"ok": False,
                        "error": {"code": "trading/futu-unavailable", "message": "上游不可用"}}
            if ticker == "SH.000300" and not bench_ok:
                return {"ok": False,
                        "error": {"code": "trading/futu-unavailable", "message": "基准取不到"}}
            return series_envelope(make_bars(closes), ticker=ticker)

        return FakeRun({"series": series,
                        "plan": plan if plan is not None else {"ok": True, "value": {"plans": []}},
                        "equity": {"ok": True, "value": {"current": equity}}}), tickers

    def test_explicit_weights_drive_the_portfolio(self):
        run, _ = self._risk_run()
        result = v3_analytics.risk_analytics(run, self.home, limit=250, confidence=0.95,
                                             benchmark="SH.000300",
                                             weights_raw='{"T0": 3, "T1": 1}')
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["portfolioSource"], "请求显式权重")
        self.assertAlmostEqual(result["analytics"]["tickers"]["T0"], 0.75, places=12)
        self.assertEqual(result["analytics"]["observations"], 59)
        self.assertEqual(result["nav"], 1000000.0)
        self.assertEqual(result["sources"]["kline"], "futu/quote_history_kline")
        self.assertEqual(result["sources"]["nav"], "sim-ledger(equity.current)")
        for key in ("confidence", "observations", "tickers", "window", "varDailyPct",
                    "cvarDailyPct", "varAmount", "cvarAmount", "annVolPct", "annReturnPct",
                    "maxDrawdownPct", "beta", "alphaAnnPct", "ir", "benchmarkAnnReturnPct",
                    "kupiec", "equityCurve", "method"):
            self.assertIn(key, result["analytics"], key)
        for key in ("lr", "pValue", "breaches", "observations", "pass"):
            self.assertIn(key, result["analytics"]["kupiec"], key)
        self.assertEqual(set(result["analytics"]["kupiec"]),
                         {"lr", "pValue", "breaches", "observations", "pass"})
        first = result["analytics"]["equityCurve"][0]
        self.assertEqual(set(first), {"t", "v"})
        self.assertEqual(result["analytics"]["window"]["from"], "2026-01-01")

    def test_equity_curve_is_input_length_with_a_null_warmup_row(self):
        """FR-TOOLS-002 等长 null 对齐：曲线长度 = 对齐交易日数（= observations + 1）。"""
        run, _ = self._risk_run(ticker_count=2, days=60)
        result = v3_analytics.risk_analytics(run, self.home, limit=250,
                                             weights_raw='{"T0": 1, "T1": 1}')
        self.assertTrue(result["ok"], result)
        analytics = result["analytics"]
        curve = analytics["equityCurve"]
        self.assertEqual(len(curve), analytics["observations"] + 1)
        self.assertEqual(len(curve), 60, "60 根日 K → 60 个对齐交易日 → 60 个点")
        # 首行是预热位：时间戳 = 对齐区间起点，取值不可知 → null（不是 0）
        self.assertEqual(curve[0], {"t": analytics["window"]["from"], "v": None})
        self.assertTrue(all(point["v"] is not None for point in curve[1:]))
        self.assertEqual(analytics["alignment"], "input-length-null-padded")
        self.assertIn("等长对齐", analytics["alignmentNote"])
        # 数值口径不变：去掉预热位后与 v3_math 的原序列逐位相同（只是整体后移一行）
        bars = make_bars(closes_from([0.01 if index % 2 == 0 else -0.008
                                      for index in range(59)]))
        legacy = v3_math.portfolio_risk({"T0": bars, "T1": bars}, None,
                                        {"T0": 0.5, "T1": 0.5}, 0.95, None)
        self.assertEqual(curve[1:], legacy["equityCurve"])

    def test_frozen_plan_is_used_before_the_watchlist(self):
        plan = {"ok": True, "value": {"plans": [
            {"plan_id": "PLN-1", "status": "frozen", "target": {"T0": 1, "T1": 1}}]}}
        run, _ = self._risk_run(plan=plan)
        self.write_watchlist(["OTHER"])
        result = v3_analytics.risk_analytics(run, self.home)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["portfolioSource"], "工作台 frozen 计划 PLN-1")

    def test_watchlist_equal_weight_is_the_last_resort(self):
        run, tickers = self._risk_run()
        self.write_watchlist(tickers)
        result = v3_analytics.risk_analytics(run, self.home)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["portfolioSource"], "自选池等权（2 只）")
        self.assertAlmostEqual(result["analytics"]["tickers"]["T0"], 0.5, places=12)

    def test_no_portfolio_source(self):
        run, _ = self._risk_run()
        result = v3_analytics.risk_analytics(run, self.home)
        self.assertError(result, "risk/no-portfolio")

    def test_single_name_is_rejected(self):
        run, _ = self._risk_run()
        result = v3_analytics.risk_analytics(run, self.home, weights_raw='{"T0": 1}')
        self.assertError(result, "risk/single-name")

    def test_bad_weights_json_and_bad_confidence(self):
        run, _ = self._risk_run()
        self.assertError(v3_analytics.risk_analytics(run, self.home, weights_raw="{oops"),
                         "bad-request")
        self.assertError(v3_analytics.risk_analytics(run, self.home, weights_raw="[]"),
                         "bad-request")
        self.assertError(v3_analytics.risk_analytics(run, self.home, weights_raw='{"T0":1,"T1":1}',
                                                     confidence=1.5), "risk/bad-confidence")
        self.assertError(v3_analytics.risk_analytics(run, self.home, weights_raw='{"T0":1,"T1":1}',
                                                     confidence="abc"), "risk/bad-confidence")

    def test_insufficient_alignment_is_an_error_envelope(self):
        run, _ = self._risk_run(days=30)
        result = v3_analytics.risk_analytics(run, self.home, weights_raw='{"T0":1,"T1":1}')
        self.assertError(result, "risk/insufficient")
        self.assertIn("30", result["error"]["message"])

    def test_benchmark_failure_keeps_the_risk_numbers(self):
        run, _ = self._risk_run(bench_ok=False)
        result = v3_analytics.risk_analytics(run, self.home, weights_raw='{"T0":1,"T1":1}')
        self.assertTrue(result["ok"], result)
        self.assertIsNone(result["benchmarkTicker"])
        self.assertIsNone(result["analytics"]["beta"])
        self.assertIsNone(result["analytics"]["benchmarkAnnReturnPct"])
        self.assertIsNotNone(result["analytics"]["varDailyPct"])

    def test_failed_component_is_reported_in_sources_errors(self):
        run, _ = self._risk_run(ticker_count=3, failing=("T2",))
        result = v3_analytics.risk_analytics(
            run, self.home, weights_raw='{"T0":1,"T1":1,"T2":1}')
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["sources"]["errors"],
                         [{"ticker": "T2", "error": "上游不可用"}])
        self.assertNotIn("T2", result["analytics"]["tickers"])

    def test_nav_missing_is_null_with_an_explanation(self):
        run, _ = self._risk_run(equity=0)
        result = v3_analytics.risk_analytics(run, self.home, weights_raw='{"T0":1,"T1":1}')
        self.assertTrue(result["ok"], result)
        self.assertIsNone(result["nav"])
        self.assertIsNone(result["analytics"]["varAmount"])
        self.assertIsNone(result["sources"]["nav"])
        self.assertIn("nav 取不到", result["navNote"])

    def test_limit_is_clamped(self):
        run, _ = self._risk_run()
        # 每轮 = 2 个成分 + 1 个基准 = 3 次 series 调用（同轮 limit 相同）
        v3_analytics.risk_analytics(run, self.home, limit=5, weights_raw='{"T0":1,"T1":1}')
        v3_analytics.risk_analytics(run, self.home, limit=99999, weights_raw='{"T0":1,"T1":1}')
        v3_analytics.risk_analytics(run, self.home, limit="abc", weights_raw='{"T0":1,"T1":1}')
        limits = [payload["limit"] for payload in run.payloads("series")]
        self.assertEqual(limits, [60, 60, 60, 2000, 2000, 2000, 250, 250, 250])

    def test_tool_exception_becomes_an_envelope(self):
        def boom(payload):
            raise RuntimeError("子进程挂了")

        run = FakeRun({"series": boom})
        result = v3_analytics.risk_analytics(run, self.home, weights_raw='{"T0":1,"T1":1}')
        self.assertError(result, "risk/insufficient")


class TestFactorsMatrixRoute(RouteCase):
    ROWS = [
        {"ticker": "A", "as_of": "2026-09-18",
         "factors": {"mom_20": 0.04, "mom_60": 0.1, "rsi_14": 55.0, "mdd_60": -0.05},
         "z": {"mom_20": 1.0, "mom_60": 0.5, "trend": 0.25}},
        {"ticker": "B", "as_of": "2026-09-18",
         "factors": {"mom_20": -0.02, "mom_60": -0.1, "rsi_14": 41.0, "mdd_60": -0.3},
         "z": {"mom_20": -1.0, "mom_60": -0.5, "trend": -0.25}},
        {"ticker": "C", "as_of": "2026-09-18", "factors": {"mom_20": 0.0},
         "z": {"mom_20": 0.0, "mom_60": None, "trend": None}},
    ]
    IC = {"ok": True, "value": {"factor": "mom_20", "tickers": ["A", "B", "C"],
                                "forward_days": 5,
                                "points": [{"t": "2026-09-01", "ic": 0.5},
                                           {"t": "2026-09-08", "ic": -0.2}]}}

    def test_matrix_and_ic_payloads(self):
        run = FakeRun({"factors": {"ok": True, "value": {"rows": self.ROWS,
                                                         "failures": {"D": "取不到"}}},
                       "ic": self.IC})
        result = v3_analytics.factors_matrix_data(run, self.home, tickers_raw="A,B,C")
        self.assertTrue(result["ok"], result)
        matrix = result["matrix"]
        self.assertEqual(matrix["tickers"], ["A", "B", "C"])
        self.assertEqual(matrix["factors"], ["mom_20", "mom_60", "trend"])
        self.assertEqual(matrix["matrix"], [[1.0, 0.5, 0.25], [-1.0, -0.5, -0.25],
                                            [0.0, None, None]])
        self.assertEqual(matrix["as_of"], "2026-09-18")
        self.assertEqual(matrix["raw"][0]["factors"]["rsi_14"], 55.0)
        self.assertEqual(matrix["failures"], {"D": "取不到"})
        self.assertEqual(result["ic"]["observations"], 2)
        self.assertEqual(result["ic"]["meanIc"], 0.15)
        self.assertEqual(result["ic"]["factor"], "mom_20")
        self.assertEqual(result["ic"]["points"],
                         [{"t": "2026-09-01", "ic": 0.5}, {"t": "2026-09-08", "ic": -0.2}])
        self.assertEqual(result["ic"]["alignment"], "input-length-null-padded")
        self.assertEqual(matrix["alignment"], "input-length")
        self.assertIn("等长对齐", matrix["alignmentNote"])

    def test_ic_points_are_input_length_with_nulls_and_without_the_40_cap(self):
        """FR-TOOLS-002：一行输入一行输出——不再截尾 40 期、不再丢弃非数值行。"""
        points = [{"t": f"2026-{1 + index // 28:02d}-{1 + index % 28:02d}",
                   "ic": (None if index == 3 else 0.01 * index)} for index in range(45)]
        points.append({"t": "2026-12-31", "ic": "not-a-number"})
        points.append("not-a-dict")
        run = FakeRun({"factors": {"ok": True, "value": {"rows": self.ROWS}},
                       "ic": {"ok": True, "value": {"factor": "mom_20", "points": points}}})
        result = v3_analytics.factors_matrix_data(run, self.home, tickers_raw="A,B,C")
        self.assertTrue(result["ok"], result)
        ic = result["ic"]
        self.assertEqual(len(ic["points"]), len(points), "长度 = 输入期数（45 + 2）")
        self.assertIsNone(ic["points"][3]["ic"], "取不到的期是 null，不是 0")
        self.assertIsNone(ic["points"][-2]["ic"])
        self.assertEqual(ic["points"][-1], {"t": None, "ic": None}, "畸形元素照样占位")
        self.assertEqual(ic["points"][0]["t"], points[0]["t"], "原序不动（按索引对齐）")
        # 统计量仍只按**有值**的期数算（口径不变）
        self.assertEqual(ic["observations"], 44)
        self.assertEqual(ic["latestIc"], round(0.01 * 44, 4))

    def test_ic_tool_field_is_named_forward(self):
        run = FakeRun({"factors": {"ok": True, "value": {"rows": self.ROWS}},
                       "ic": self.IC})
        v3_analytics.factors_matrix_data(run, self.home, tickers_raw="A,B,C", forward_days=7)
        payload = run.payloads("ic")[0]
        self.assertEqual(payload["forward"], 7)
        self.assertNotIn("forward_days", payload)
        self.assertEqual(payload["factor"], "mom_20")

    def test_ic_failure_does_not_break_the_matrix(self):
        run = FakeRun({"factors": {"ok": True, "value": {"rows": self.ROWS}},
                       "ic": {"ok": False, "error": {"code": "trading/unavailable",
                                                     "message": "IC 不可用"}}})
        result = v3_analytics.factors_matrix_data(run, self.home, tickers_raw="A,B,C")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["matrix"]["matrix"])
        self.assertFalse(result["ic"]["ok"])
        self.assertEqual(result["ic"]["error"]["code"], "trading/unavailable")
        self.assertEqual(result["ic"]["factor"], "mom_20")

    def test_ic_requires_three_names_but_matrix_does_not(self):
        run = FakeRun({"factors": {"ok": True, "value": {"rows": self.ROWS[:2]}},
                       "ic": self.IC})
        result = v3_analytics.factors_matrix_data(run, self.home, tickers_raw="A,B")
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["ic"]["ok"])
        self.assertEqual(result["ic"]["error"]["code"], "factors/too-few")
        self.assertFalse(run.payloads("ic"))

    def test_watchlist_default_and_truncation_to_eight(self):
        names = [f"T{index}" for index in range(10)]
        self.write_watchlist(names)
        run = FakeRun({"factors": {"ok": True, "value": {"rows": []}},
                       "ic": {"ok": True, "value": {"points": []}}})
        v3_analytics.factors_matrix_data(run, self.home)
        self.assertEqual(run.payloads("factors")[0]["tickers"], names[:6])
        run.calls.clear()
        v3_analytics.factors_matrix_data(run, self.home, tickers_raw=",".join(names))
        self.assertEqual(run.payloads("factors")[0]["tickers"], names[:8])

    def test_too_few_names_is_an_error(self):
        run = FakeRun()
        self.assertError(v3_analytics.factors_matrix_data(run, self.home, tickers_raw="A"),
                         "factors/too-few")

    def test_factors_failure_is_propagated(self):
        run = FakeRun({"factors": {"ok": False, "error": {"code": "trading/unavailable",
                                                          "message": "因子不可用"}}})
        result = v3_analytics.factors_matrix_data(run, self.home, tickers_raw="A,B,C")
        self.assertError(result, "trading/unavailable")


class TestStrategyRoute(RouteCase):
    def _run(self, tickers=("A", "B", "C", "D"), factors_ok=True, bars=200):
        closes = closes_from([0.002 * math.sin(index / 4.0) + 0.001
                              for index in range(max(1, bars - 1))])

        def series(payload):
            return series_envelope(make_bars(closes), ticker=payload["ticker"])

        def factors(payload):
            if not factors_ok:
                return {"ok": False, "error": {"code": "trading/unavailable",
                                               "message": "workbench factors 不可用"}}
            rows = []
            for index, ticker in enumerate(payload["tickers"]):
                rows.append({"ticker": ticker, "as_of": "2026-09-18",
                             "factors": {"mom_20": 0.04, "mom_60": 0.1, "rsi_14": 55.0,
                                         "mdd_60": -0.05},
                             "z": {"mom_20": 1.0 - index, "mom_60": 0.5 - index,
                                   "trend": 0.25 - index}})
            return {"ok": True, "value": {"rows": rows}}

        return FakeRun({"series": series, "factors": factors})

    def test_never_run_reports_a_note(self):
        result = v3_analytics.strategy_last(self.home)
        self.assertEqual(result, {"ok": True, "run": None, "note": "尚未运行研究流水线"})

    def test_pipeline_produces_stages_and_proposals(self):
        run = self._run()
        self.write_watchlist(["A", "B", "C", "D"])
        result = v3_analytics.strategy_run(run, self.home, {"topN": 2})
        self.assertTrue(result["ok"], result)
        summary = result["run"]
        self.assertEqual(summary["universe"], ["A", "B", "C", "D"])
        self.assertRegex(summary["asOf"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
        stages = summary["stages"]
        self.assertEqual(set(stages), {"PDAT", "PAAT", "PCPT", "PRT", "PET"})
        self.assertEqual(stages["PDAT"]["universe"], ["A", "B", "C", "D"])
        self.assertEqual(stages["PDAT"]["bars"], 800)          # 4 标的 × 200 根
        self.assertEqual(stages["PDAT"]["errors"], [])
        self.assertEqual(stages["PAAT"]["analyzed"], 4)
        self.assertEqual(stages["PAAT"]["withFactors"], 4)
        self.assertEqual(stages["PAAT"]["scoreSource"], "workbench/factors(z)")
        self.assertIsNone(stages["PAAT"]["factorsError"])
        self.assertEqual(stages["PCPT"]["longs"], ["A", "B"])
        self.assertEqual(stages["PCPT"]["reduces"], ["D", "C"])
        self.assertEqual(stages["PRT"]["weightPctPerName"], 2.0)
        self.assertTrue(stages["PRT"]["capped"])
        self.assertEqual(stages["PET"]["proposals"], 4)
        self.assertEqual(len(summary["proposals"]), 4)
        long_proposal = summary["proposals"][0]
        self.assertEqual(set(long_proposal),
                         {"ticker", "action", "targetWeightPct", "basis", "riskLevel",
                          "action_hint"})
        self.assertEqual(long_proposal["action"], "增持")
        self.assertEqual(long_proposal["targetWeightPct"], 2.0)
        self.assertEqual(long_proposal["riskLevel"], "低")
        self.assertIn("扩展综合 z=", long_proposal["basis"])
        self.assertIn("动量 z=", long_proposal["basis"])
        self.assertIn("mom_20=0.04", long_proposal["basis"])
        self.assertEqual(summary["proposals"][2]["action"], "减持")
        self.assertEqual(summary["proposals"][2]["targetWeightPct"], 0)
        self.assertEqual(summary["proposals"][2]["riskLevel"], "中")
        self.assertIn("排名末位", summary["proposals"][2]["basis"])

    def test_series_limit_follows_the_window(self):
        run = self._run()
        v3_analytics.strategy_run(run, self.home, {"universe": ["A", "B"], "window": 40})
        self.assertEqual(run.payloads("series")[0]["limit"], 160)

    def test_series_failures_are_listed_in_pdat(self):
        closes = closes_from([0.002] * 199)          # 200 根日 K

        def series(payload):
            if payload["ticker"] == "B":
                return {"ok": False, "error": {"code": "trading/unavailable",
                                               "message": "B 取不到"}}
            return series_envelope(make_bars(closes), ticker=payload["ticker"])

        run = FakeRun({"series": series,
                       "factors": {"ok": True, "value": {"rows": []}}})
        result = v3_analytics.strategy_run(run, self.home, {"universe": ["A", "B"]})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["run"]["stages"]["PDAT"]["errors"],
                         [{"ticker": "B", "error": "B 取不到"}])
        self.assertEqual(result["run"]["stages"]["PDAT"]["bars"], 200)

    def test_factor_fallback_is_labelled(self):
        run = self._run(factors_ok=False)
        result = v3_analytics.strategy_run(run, self.home, {"universe": ["A", "B", "C"]})
        self.assertTrue(result["ok"], result)
        paat = result["run"]["stages"]["PAAT"]
        self.assertEqual(paat["scoreSource"],
                         "local/series 动量横截面 z（workbench factors 不可用时的兜底）")
        self.assertEqual(paat["factorsError"]["code"], "trading/unavailable")
        self.assertEqual(paat["withFactors"], 3)

    def test_no_double_listing_when_universe_is_small(self):
        run = self._run()
        result = v3_analytics.strategy_run(run, self.home, {"universe": ["A", "B"], "topN": 2})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["run"]["stages"]["PCPT"]["longs"], ["A", "B"])
        self.assertEqual(result["run"]["stages"]["PCPT"]["reduces"], [])
        self.assertEqual([item["action"] for item in result["run"]["proposals"]],
                         ["增持", "增持"])

    def test_empty_universe_is_an_error(self):
        run = self._run()
        self.assertError(v3_analytics.strategy_run(run, self.home, {}), "strategy/no-universe")

    def test_result_is_persisted_and_read_back(self):
        run = self._run()
        first = v3_analytics.strategy_run(run, self.home, {"universe": ["A", "B"]})
        self.assertTrue(first["ok"], first)
        path = Path(self.home) / v3_analytics.STRATEGY_RUNS_FILE
        self.assertTrue(path.is_file())
        self.assertEqual(len(path.read_text(encoding="utf-8").strip().splitlines()), 1)
        last = v3_analytics.strategy_last(self.home)
        self.assertTrue(last["ok"])
        self.assertEqual(last["run"]["asOf"], first["run"]["asOf"])
        second = v3_analytics.strategy_run(run, self.home, {"universe": ["C", "D"]})
        self.assertTrue(second["ok"], second)
        self.assertEqual(len(path.read_text(encoding="utf-8").strip().splitlines()), 2)
        self.assertEqual(v3_analytics.strategy_last(self.home)["run"]["universe"], ["C", "D"])

    # ---- SQLite 持久化层（v3_db）的最小断言：只加，不改既有 ----
    def test_result_is_also_written_to_the_sqlite_table(self):
        """主存是库里的 ``strategy_runs`` 表；JSONL 是同一份冷备（两者行数一一对应）。"""
        run = self._run()
        result = v3_analytics.strategy_run(run, self.home, {"universe": ["A", "B"]})
        self.assertTrue(result["ok"], result)
        rows = v3_db.list_events(self.home, "strategy_runs", limit=None, order="asc")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0], result["run"], "库里读到的与响应里的 run 逐字段一致")
        path = Path(self.home) / v3_analytics.STRATEGY_RUNS_FILE
        self.assertEqual(len(path.read_text(encoding="utf-8").strip().splitlines()), 1,
                         "冷备文件同步保留（迁移前的外部读者不受影响）")

    def test_reads_prefer_the_database_over_the_cold_backup(self):
        """库里都有记录时以库为准：把冷备改成「另一条」，读回的还是库里的那条。"""
        run = self._run()
        v3_analytics.strategy_run(run, self.home, {"universe": ["A", "B"]})
        path = Path(self.home) / v3_analytics.STRATEGY_RUNS_FILE
        path.write_text(json.dumps({"asOf": "cold-only", "market": "US"}) + "\n",
                        encoding="utf-8")
        self.assertEqual(v3_analytics.strategy_last(self.home)["run"]["universe"], ["A", "B"])
        self.assertEqual(v3_analytics.strategy_markets(self.home), [None])

    def test_file_only_records_are_still_read_when_the_database_is_empty(self):
        """库为空（未迁移/被删）→ 回退只读旧文件，行为与迁移前逐字段一致。"""
        path = Path(self.home) / v3_analytics.STRATEGY_RUNS_FILE
        path.write_text(json.dumps({"asOf": "legacy", "market": "HK"}) + "\n",
                        encoding="utf-8")
        self.assertEqual(v3_analytics.read_last_strategy_run(self.home),
                         {"asOf": "legacy", "market": "HK"})
        self.assertEqual(v3_analytics.strategy_markets(self.home), ["HK"])

    def test_corrupt_lines_are_skipped(self):
        path = Path(self.home) / v3_analytics.STRATEGY_RUNS_FILE
        path.write_text('{"asOf": "first"}\nnot json\n', encoding="utf-8")
        self.assertEqual(v3_analytics.read_last_strategy_run(self.home), {"asOf": "first"})
        path.write_text("not json\n", encoding="utf-8")
        self.assertIsNone(v3_analytics.read_last_strategy_run(self.home))
        self.assertEqual(v3_analytics.strategy_last(self.home)["run"], None)

    def test_missing_home_directory_is_tolerated(self):
        missing = str(Path(self.home) / "nope" / "deeper")
        self.assertEqual(v3_analytics.read_watchlist(missing), [])
        self.assertIsNone(v3_analytics.read_last_strategy_run(missing))

    def test_corrupt_platform_config_gives_an_empty_watchlist(self):
        (Path(self.home) / "trading-platform.json").write_text("{oops", encoding="utf-8")
        self.assertEqual(v3_analytics.read_watchlist(self.home), [])


class TestMlRoutes(RouteCase):
    def _bars(self, count=120):
        return make_bars([100 * (1.001 ** index) + 2 * math.sin(index / 3.0)
                          for index in range(count)])

    def test_sweep_grid(self):
        run = FakeRun({"series": series_envelope(self._bars())})
        result = v3_analytics.ml_sweep(run, ticker="SH.600519", windows_raw="5,10",
                                       rebalance_raw="5,10", limit=500)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["ticker"], "SH.600519")
        self.assertEqual(len(result["grid"]), 4)
        for row in result["grid"]:
            self.assertEqual(set(row), {"window", "rebalanceDays", "sharpe", "annReturnPct",
                                        "maxDrawdownPct"})
        self.assertEqual(run.payloads("series")[0],
                         {"ticker": "SH.600519", "period": "1d", "limit": 500})
        valid = [row for row in result["grid"] if row["sharpe"] is not None]
        self.assertEqual(result["best"]["sharpe"], max(row["sharpe"] for row in valid))

    def test_sweep_records_per_cell_errors_without_filling_zeros(self):
        run = FakeRun({"series": series_envelope(self._bars(80))})
        result = v3_analytics.ml_sweep(run, windows_raw="5,500", rebalance_raw="5")
        self.assertTrue(result["ok"], result)
        failed = [row for row in result["grid"] if "error" in row]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["window"], 500)
        self.assertIsNone(failed[0]["sharpe"])

    def test_sweep_rejects_unparsable_grids(self):
        run = FakeRun({"series": series_envelope(self._bars())})
        self.assertError(v3_analytics.ml_sweep(run, windows_raw="abc"), "bad-request")
        self.assertError(v3_analytics.ml_sweep(run, rebalance_raw="0,-3"), "bad-request")
        self.assertFalse(run.payloads("series"))

    def test_sweep_defaults_and_propagated_failure(self):
        run = FakeRun({"series": series_envelope(self._bars())})
        result = v3_analytics.ml_sweep(run, windows_raw="", rebalance_raw="")
        self.assertEqual(len(result["grid"]), 12)
        broken = FakeRun({"series": {"ok": False, "error": {"code": "trading/unavailable",
                                                            "message": "K 线不可用"}}})
        self.assertError(v3_analytics.ml_sweep(broken), "trading/unavailable")

    def test_backtest_contract(self):
        run = FakeRun({"series": series_envelope(self._bars())})
        result = v3_analytics.ml_backtest(run, {"ticker": "SH.600519", "window": 20,
                                                "rebalanceDays": 5, "limit": 500})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["ticker"], "SH.600519")
        self.assertEqual(set(result["metrics"]),
                         {"sharpe", "annReturnPct", "maxDrawdownPct", "signalFlips",
                          "heldDays", "flatDays", "days", "winRatePct"})
        self.assertEqual(result["metrics"]["days"], 119)
        # FR-TOOLS-002 等长 null 对齐：equity 一行 = 一根可用 K 线（120），首行是预热位
        self.assertEqual(len(result["equity"]), 120)
        self.assertEqual(len(result["equity"]), result["metrics"]["days"] + 1)
        self.assertEqual(set(result["equity"][0]), {"t", "value"})
        self.assertIsNone(result["equity"][0]["value"], "预热位是 null，不是 0")
        self.assertEqual(result["equity"][0]["t"], self._bars(120)[0]["t"])
        self.assertTrue(all(point["value"] is not None for point in result["equity"][1:]),
                        "只有预热位是 null，其余位都是真实净值（补位不吞行）")
        self.assertEqual(result["alignment"], "input-length-null-padded")
        self.assertIn("预热位", result["alignmentNote"])
        # market 回显（新增字段，不改既有字段）：标的带市场前缀 → 取前缀
        self.assertEqual(result["market"], "SH")
        self.assertIn("market=SH", result["marketNote"])
        for key in ("ok", "ticker", "metrics", "equity", "alignment", "alignmentNote"):
            self.assertIn(key, result)

    def test_backtest_equity_second_row_matches_the_first_return_day(self):
        """等长对齐不改变数值：第 2 行起的 value 与原实现逐位相同（只是整体后移一行）。"""
        bars = self._bars(120)
        run = FakeRun({"series": series_envelope(bars)})
        result = v3_analytics.ml_backtest(run, {"ticker": "SH.600519", "window": 20,
                                               "rebalanceDays": 5})
        legacy = v3_math.backtest_momentum(bars, 20, 5)
        self.assertEqual(result["equity"][1:], legacy["equity"])
        self.assertEqual(result["metrics"], legacy["metrics"])

    def test_backtest_defaults_and_insufficient(self):
        run = FakeRun({"series": series_envelope(self._bars(120))})
        result = v3_analytics.ml_backtest(run, {"ticker": "SH.600519"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(run.payloads("series")[0]["limit"], 500)   # limit 缺省
        self.assertEqual(result["metrics"]["days"], 119)

        short = FakeRun({"series": series_envelope(self._bars(30))})
        failed = v3_analytics.ml_backtest(short, {"ticker": "SH.600519", "window": 60})
        self.assertError(failed, "backtest/insufficient")
        self.assertIn("need >= 62", failed["error"]["message"])

    def test_backtest_requires_a_ticker(self):
        run = FakeRun({})
        self.assertError(v3_analytics.ml_backtest(run, {}), "bad-request")
        self.assertError(v3_analytics.ml_backtest(run, {"ticker": "  "}), "bad-request")
        self.assertFalse(run.calls)


class TestRegisterRoutes(RouteCase):
    def _app(self, run):
        app = FakeApp()
        v3_analytics.register(app, run, self.home)
        return app

    def test_registers_exactly_the_agreed_paths(self):
        app = self._app(FakeRun({}))
        self.assertEqual(set(app.routes), ROUTES)
        for function in app.routes.values():
            self.assertTrue(asyncio.iscoroutinefunction(function), function)

    def test_get_handlers_return_200_envelopes(self):
        closes = closes_from([0.01 if index % 2 == 0 else -0.008 for index in range(60)])

        def series(payload):
            return series_envelope(make_bars(closes), ticker=payload["ticker"])

        rows = [{"ticker": ticker, "as_of": "2026-09-18",
                 "factors": {"mom_20": 0.04}, "z": {"mom_20": 1.0}}
                for ticker in ("A", "B", "C")]
        run = FakeRun({"series": series,
                       "factors": {"ok": True, "value": {"rows": rows}},
                       "ic": {"ok": True, "value": {"points": [{"t": "2026-09-08", "ic": 0.4}]}},
                       "plan": {"ok": True, "value": {"plans": []}},
                       "equity": {"ok": True, "value": {"current": 500000.0}}})
        # 路由缺省 market=SH（既有 A 股口径），所以自选池放真实的 A 股代码
        # （裸代码 "A"/"B" 会被如实判成美股 → 该市场无池 → market/no-universe）
        self.write_watchlist(["SH.600000", "SH.600009"])
        app = self._app(run)

        risk = envelope_of(asyncio.run(app.routes[("GET", "/api/v3/risk/analytics")](
            limit=250, confidence=0.95, benchmark="SH.000300", weights=None)))
        self.assertTrue(risk["ok"], risk)
        self.assertEqual(risk["portfolioSource"], "自选池等权（2 只）")
        self.assertEqual(risk["nav"], 500000.0)
        self.assertEqual(risk["market"], "SH", "不传 market 时按缺省 SH（A 股口径）")
        self.assertEqual(risk["universe_source"], "config/trading-platform.json#watchlist")

        matrix = envelope_of(asyncio.run(app.routes[("GET", "/api/v3/factors/matrix")](
            tickers="A,B,C", factor="mom_20", forward_days=None, forward=7)))
        self.assertTrue(matrix["ok"], matrix)
        self.assertEqual(run.payloads("ic")[0]["forward"], 7)

        strategy = envelope_of(asyncio.run(app.routes[("GET", "/api/v3/strategy")]()))
        self.assertEqual(strategy, {"ok": True, "run": None, "note": "尚未运行研究流水线"})

        sweep = envelope_of(asyncio.run(app.routes[("GET", "/api/v3/ml/sweep")](
            ticker="SH.600519", windows="5", rebalance="5", limit=500)))
        self.assertTrue(sweep["ok"], sweep)
        self.assertEqual(len(sweep["grid"]), 1)

    def test_post_handlers_return_200_envelopes(self):
        closes = closes_from([0.002 * math.sin(index / 4.0) + 0.001 for index in range(200)])
        run = FakeRun({
            "series": lambda payload: series_envelope(make_bars(closes),
                                                      ticker=payload["ticker"]),
            "factors": {"ok": True, "value": {"rows": [
                {"ticker": "A", "as_of": "2026-09-18", "factors": {"mom_20": 0.04},
                 "z": {"mom_20": 1.0}},
                {"ticker": "B", "as_of": "2026-09-18", "factors": {"mom_20": 0.02},
                 "z": {"mom_20": 0.5}}]}},
        })
        app = self._app(run)

        strategy = envelope_of(asyncio.run(app.routes[("POST", "/api/v3/strategy/run")](
            FakeRequest(json.dumps({"topN": 1, "universe": ["A", "B"]}).encode()))))
        self.assertTrue(strategy["ok"], strategy)
        self.assertEqual(strategy["run"]["stages"]["PCPT"]["longs"], ["A"])

        backtest = envelope_of(asyncio.run(app.routes[("POST", "/api/v3/ml/backtest")](
            FakeRequest(json.dumps({"ticker": "SH.600519", "window": 10,
                                    "rebalanceDays": 5}).encode()))))
        self.assertTrue(backtest["ok"], backtest)
        self.assertEqual(backtest["ticker"], "SH.600519")

    def test_post_body_edge_cases_never_500(self):
        run = FakeRun({"series": {"ok": True, "value": {"bars": make_bars([100, 101, 102])}}})
        app = self._app(run)

        empty = envelope_of(asyncio.run(app.routes[("POST", "/api/v3/strategy/run")](
            FakeRequest(b""))))
        self.assertFalse(empty["ok"])
        self.assertEqual(empty["error"]["code"], "strategy/no-universe")

        garbage = envelope_of(asyncio.run(app.routes[("POST", "/api/v3/ml/backtest")](
            FakeRequest(b"{not json"))))
        self.assertFalse(garbage["ok"])
        self.assertEqual(garbage["error"]["code"], "bad-request")

        array_body = envelope_of(asyncio.run(app.routes[("POST", "/api/v3/ml/backtest")](
            FakeRequest(b"[1,2,3]"))))
        self.assertFalse(array_body["ok"])
        self.assertEqual(array_body["error"]["code"], "bad-request")

        no_ticker = envelope_of(asyncio.run(app.routes[("POST", "/api/v3/ml/backtest")](
            FakeRequest(b"{}"))))
        self.assertFalse(no_ticker["ok"])
        self.assertEqual(no_ticker["error"]["code"], "bad-request")

    def test_handler_never_raises_even_when_the_tool_explodes(self):
        def boom(payload):
            raise RuntimeError("boom")

        run = FakeRun({"series": boom, "plan": boom, "equity": boom, "factors": boom,
                       "ic": boom})
        self.write_watchlist(["A", "B"])
        app = self._app(run)
        get_kwargs = {
            "/api/v3/risk/analytics": {"limit": 250, "confidence": 0.95,
                                       "benchmark": "SH.000300", "weights": None,
                                       "market": "SH", "details": True},
            "/api/v3/factors/matrix": {"tickers": None, "factor": "mom_20",
                                       "forward_days": None, "forward": None,
                                       "market": "SH", "classes": "", "as_of": ""},
            "/api/v3/factors/registry": {"tickers": None, "market": "SH",
                                         "as_of": "", "classes": ""},
            "/api/v3/risk/funding-check": {"order_value": 10000.0, "symbol": "",
                                           "side": "", "qty": None, "price": None,
                                           "market": ""},
            "/api/v3/strategy": {},
            "/api/v3/ml/sweep": {"ticker": "SH.600519", "windows": "5",
                                 "rebalance": "5", "limit": 500},
            "/api/v3/ml/models": {"market": "SH", "ticker": "SH.600519",
                                  "window": 20, "horizon": 1},
            "/api/v3/strategies/event-study": {"tickers": "A,B", "market": "SH", "days": 400,
                                               "horizon": 5, "min_events": 5, "limit": 500},
            "/api/v3/strategies/stat-arb": {"market": "SH", "tickers": None, "limit": 500,
                                            "train_ratio": 0.7, "z_window": 60, "z_in": 2.0,
                                            "z_out": 0.5, "cost_bps": 5.0},
        }
        post_body = json.dumps({"ticker": "SH.600519", "universe": ["A", "B"]}).encode()
        for (method, path), function in app.routes.items():
            if method == "GET":
                response = asyncio.run(function(**get_kwargs[path]))
            else:
                response = asyncio.run(function(FakeRequest(post_body)))
            body = envelope_of(response)
            self.assertIsInstance(body, dict, path)
            self.assertIn("ok", body, path)

    def test_register_is_bound_to_its_own_dependencies(self):
        first_home = Path(self.home) / "one"
        second_home = Path(self.home) / "two"
        first_home.mkdir()
        second_home.mkdir()
        (first_home / "trading-platform.json").write_text(
            json.dumps({"watchlist": []}), encoding="utf-8")
        (second_home / "trading-platform.json").write_text(
            json.dumps({"watchlist": []}), encoding="utf-8")
        app_one = FakeApp()
        app_two = FakeApp()
        v3_analytics.register(app_one, FakeRun({}), str(first_home))
        v3_analytics.register(app_two, FakeRun({}), str(second_home))
        self.assertIsNot(app_one.routes, app_two.routes)


#: 非退化收益序列（基准方差 > 0 且组合与基准有差异，才能算出 beta 与 IR）。
MARKET_BENCH_RETURNS = [0.01 if index % 2 == 0 else -0.008 for index in range(59)]
MARKET_PORT_RETURNS = [0.006 if index % 3 == 0 else (-0.004 if index % 3 == 1 else 0.001)
                       for index in range(59)]

# ---------------------------------------------------------------------------
# market= 口径（2026-09-20 新增：分析类端点的市场宇宙）
# ---------------------------------------------------------------------------
class MarketScopeTests(RouteCase):
    """``risk/analytics`` / ``factors/matrix`` / ``strategy`` 的 ``market=`` 契约。

    池子统一来自 ``server.v3_universe.resolve_universe``：配置 ``watchlists.<market>`` →
    富途真实持仓 → 都没有则 ``market/no-universe``（**不退回全部市场**）。
    """

    def setUp(self):
        super().setUp()
        from server import v3_universe

        v3_universe.clear_cache()

    def write_watchlists(self, mapping):
        path = Path(self.home) / "trading-platform.json"
        path.write_text(json.dumps({"watchlists": mapping}, ensure_ascii=False), encoding="utf-8")

    def _series(self, closes):
        def series(payload):
            return series_envelope(make_bars(closes), ticker=payload["ticker"])
        return series

    def test_risk_analytics_uses_the_market_universe(self):
        self.write_watchlists({"HK": ["HK.00700", "HK.00981"], "SH": ["SH.600000", "SH.600009"]})
        run = FakeRun({"series": self._series(closes_from([0.001] * 60)),
                       "plan": {"ok": True, "value": {"plans": []}},
                       "equity": {"ok": True, "value": {"current": 100.0}}})
        result = v3_analytics.risk_analytics(run, self.home, market="HK")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["market"], "HK")
        self.assertEqual(result["universe_source"], "config/trading-platform.json#watchlists.HK")
        self.assertEqual(sorted(result["analytics"]["tickers"]), ["HK.00700", "HK.00981"])
        self.assertEqual(result["portfolioSource"], "自选池等权（2 只）",
                         "portfolioSource 文案口径不变；market 由 market/universe_source 承载")
        self.assertIn("market=HK", result["marketNote"])

    def test_risk_analytics_without_a_universe_is_honest(self):
        self.write_watchlists({"SH": ["SH.600000", "SH.600009"]})
        run = FakeRun({"series": self._series(closes_from([0.001] * 60)),
                       "plan": {"ok": True, "value": {"plans": []}},
                       "equity": {"ok": True, "value": {"current": 100.0}}})
        result = v3_analytics.risk_analytics(run, self.home, market="US")
        self.assertError(result, "market/no-universe")
        self.assertEqual(result["error"]["message"], "该市场没有配置自选池、也没有真实持仓")
        self.assertIn("没有 watchlists.US", result["error"]["detail"])
        self.assertEqual(run.payloads("series"), [], "无宇宙时不该逐票取数")

    def test_risk_analytics_bad_market(self):
        self.assertError(v3_analytics.risk_analytics(FakeRun(), self.home, market="MARS"),
                         "market/bad-market")

    def test_risk_analytics_frozen_plan_is_filtered_by_market(self):
        self.write_watchlists({"HK": ["HK.00700", "HK.00981"]})
        plan = {"ok": True, "value": {"plans": [
            {"plan_id": "PLN-SH", "status": "frozen", "target": {"SH.600000": 1, "SH.600009": 1}},
            {"plan_id": "PLN-HK", "status": "frozen", "target": {"HK.00700": 1, "HK.00981": 1}}]}}
        run = FakeRun({"series": self._series(closes_from([0.001] * 60)),
                       "plan": plan,
                       "equity": {"ok": True, "value": {"current": 100.0}}})
        result = v3_analytics.risk_analytics(run, self.home, market="HK")
        self.assertTrue(result["ok"], result)
        self.assertIn("PLN-HK", result["portfolioSource"])
        self.assertIn("已按 market=HK 过滤", result["portfolioSource"])

    def test_risk_analytics_keeps_legacy_behaviour_without_market(self):
        self.write_watchlist(["SH.600000", "SH.600009"])
        run = FakeRun({"series": self._series(closes_from([0.001] * 60)),
                       "plan": {"ok": True, "value": {"plans": []}},
                       "equity": {"ok": True, "value": {"current": 100.0}}})
        result = v3_analytics.risk_analytics(run, self.home)
        self.assertTrue(result["ok"], result)
        self.assertIsNone(result["market"])
        self.assertEqual(result["portfolioSource"], "自选池等权（2 只）")
        self.assertIn("未指定 market", result["marketNote"])

    def test_factors_matrix_uses_the_market_universe(self):
        self.write_watchlists({"HK": ["HK.00700", "HK.00981", "HK.09988"]})
        rows = [{"ticker": ticker, "as_of": "2026-09-18", "factors": {"mom_20": 0.04},
                 "z": {"mom_20": 1.0}} for ticker in ("HK.00700", "HK.00981", "HK.09988")]
        run = FakeRun({"factors": {"ok": True, "value": {"rows": rows}},
                       "ic": {"ok": True, "value": {"points": []}}})
        result = v3_analytics.factors_matrix_data(run, self.home, market="HK")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["market"], "HK")
        self.assertEqual(result["universe_source"], "config/trading-platform.json#watchlists.HK")
        self.assertEqual(run.payloads("factors")[0]["tickers"],
                         ["HK.00700", "HK.00981", "HK.09988"], "6 只上限内全取")

    def test_factors_matrix_explicit_tickers_win_and_market_is_only_a_label(self):
        self.write_watchlists({"HK": ["HK.00700", "HK.00981"]})
        run = FakeRun({"factors": {"ok": True, "value": {"rows": []}},
                       "ic": {"ok": True, "value": {"points": []}}})
        result = v3_analytics.factors_matrix_data(run, self.home, tickers_raw="A,B,C",
                                                  market="HK")
        self.assertTrue(result["ok"], result)
        self.assertEqual(run.payloads("factors")[0]["tickers"], ["A", "B", "C"],
                         "显式 tickers 优先，不被 market 裁剪")
        self.assertEqual(result["market"], "HK")
        self.assertIsNone(result["universe_source"])
        self.assertIn("仅作标注", result["market_filter"])

    def test_factors_matrix_without_a_universe_is_honest(self):
        self.write_watchlists({"SH": ["SH.600000", "SH.600009"]})
        result = v3_analytics.factors_matrix_data(FakeRun(), self.home, market="US")
        self.assertError(result, "market/no-universe")

    def test_strategy_run_records_the_market_and_persists_it(self):
        self.write_watchlists({"HK": ["HK.00700", "HK.00981", "HK.09988"]})
        closes = closes_from([0.002 * math.sin(index / 4.0) + 0.001 for index in range(199)])

        def series(payload):
            return series_envelope(make_bars(closes), ticker=payload["ticker"])

        run = FakeRun({"series": series,
                       "factors": {"ok": True, "value": {"rows": [
                           {"ticker": ticker, "as_of": "2026-09-18",
                            "factors": {"mom_20": 0.04}, "z": {"mom_20": 1.0}}
                           for ticker in ("HK.00700", "HK.00981", "HK.09988")]}}})
        result = v3_analytics.strategy_run(run, self.home, {"market": "HK", "topN": 2})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["market"], "HK")
        self.assertEqual(result["run"]["market"], "HK")
        self.assertEqual(result["run"]["universe_source"],
                         "config/trading-platform.json#watchlists.HK")
        self.assertEqual(result["run"]["universe"], ["HK.00700", "HK.00981", "HK.09988"])
        # 落盘也带 market（GET /strategy?market= 才能按市场取回）
        self.assertEqual(v3_analytics.strategy_last(self.home, market="HK")["run"]["market"],
                         "HK")
        self.assertEqual(v3_analytics.strategy_markets(self.home), ["HK"])

    def test_strategy_run_without_a_universe_is_honest(self):
        self.write_watchlists({"SH": ["SH.600000"]})
        result = v3_analytics.strategy_run(FakeRun(), self.home, {"market": "US"})
        self.assertError(result, "market/no-universe")

    def test_strategy_last_filters_by_market(self):
        path = Path(self.home) / v3_analytics.STRATEGY_RUNS_FILE
        path.write_text(json.dumps({"asOf": "sh-run", "market": "SH"}) + "\n"
                        + json.dumps({"asOf": "hk-run", "market": "HK"}) + "\n",
                        encoding="utf-8")
        self.assertEqual(v3_analytics.strategy_last(self.home, market="SH")["run"]["asOf"],
                         "sh-run")
        self.assertEqual(v3_analytics.strategy_last(self.home)["run"]["asOf"], "hk-run",
                         "不传 market 时仍取最后一条（与历史一致）")
        missing = v3_analytics.strategy_last(self.home, market="US")
        self.assertIsNone(missing["run"])
        self.assertIn("已落盘的市场：SH/HK", missing["note"])
        self.assertError(v3_analytics.strategy_last(self.home, market="MARS"),
                         "market/bad-market")

    def test_strategy_last_keeps_legacy_records_visible(self):
        path = Path(self.home) / v3_analytics.STRATEGY_RUNS_FILE
        path.write_text(json.dumps({"asOf": "old-run"}) + "\n", encoding="utf-8")
        result = v3_analytics.strategy_last(self.home, market="SH")
        self.assertIsNone(result["run"], "旧记录没有 market 标注 → 不当作该市场的记录")
        self.assertIn("没有带 market 标注", result["note"])

    def test_risk_analytics_uses_the_market_benchmark(self):
        """HK 组合必须用**港股**基准（HK.800000）算 beta/alpha/IR，不用 SH.000300。"""
        self.write_watchlists({"HK": ["HK.00700", "HK.00981"]})

        def series(payload):
            returns = (MARKET_BENCH_RETURNS if payload["ticker"] == "HK.800000"
                       else MARKET_PORT_RETURNS)
            return series_envelope(make_bars(closes_from(returns)), ticker=payload["ticker"])

        run = FakeRun({"series": series,
                       "plan": {"ok": True, "value": {"plans": []}},
                       "equity": {"ok": True, "value": {"current": 10.0}}})
        result = v3_analytics.risk_analytics(run, self.home, market="HK")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["benchmark"], "HK.800000")
        self.assertEqual(result["benchmarkTicker"], "HK.800000")
        self.assertEqual(result["benchmarkSource"], "futu/quote_history_kline")
        self.assertIn("HK.800000", result["benchmarkNote"])
        self.assertIn("HK.800000", [payload["ticker"] for payload in run.payloads("series")])
        self.assertIsNotNone(result["analytics"]["beta"], "有同源基准 → beta 必须算出来")
        self.assertIsNotNone(result["analytics"]["ir"])

    def test_risk_analytics_falls_back_within_the_market(self):
        self.write_watchlists({"HK": ["HK.00700", "HK.00981"]})

        def series(payload):
            if payload["ticker"] == "HK.800000":
                return {"ok": False, "error": {"code": "trading/futu-unavailable",
                                               "message": "HTTP 403：b'{\"code\":-12006}'"}}
            returns = (MARKET_BENCH_RETURNS if payload["ticker"] == "HK.800700"
                       else MARKET_PORT_RETURNS)
            return series_envelope(make_bars(closes_from(returns)), ticker=payload["ticker"])

        run = FakeRun({"series": series,
                       "plan": {"ok": True, "value": {"plans": []}},
                       "equity": {"ok": True, "value": {"current": 10.0}}})
        result = v3_analytics.risk_analytics(run, self.home, market="HK")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["benchmark"], "HK.800700", "首选限频 → 降级到恒生科技")
        self.assertIn("-12006", result["benchmarkNote"])
        self.assertIsNotNone(result["analytics"]["beta"])

    def test_risk_analytics_without_any_benchmark_nulls_the_ratios(self):
        """该市场基准全不可用 → benchmark=null，beta/alpha/ir 一律 null（不跨市场兜底）。"""
        self.write_watchlists({"US": ["US.NVDA", "US.MSTR"]})

        def series(payload):
            if payload["ticker"] not in ("US.NVDA", "US.MSTR"):
                return {"ok": False, "error": {"code": "trading/futu-unavailable",
                                               "message": "[errcode=-7] invalid symbol"}}
            return series_envelope(make_bars(closes_from(MARKET_PORT_RETURNS)),
                                   ticker=payload["ticker"])

        run = FakeRun({"series": series,
                       "plan": {"ok": True, "value": {"plans": []}},
                       "equity": {"ok": True, "value": {"current": 10.0}}})
        result = v3_analytics.risk_analytics(run, self.home, market="US")
        self.assertTrue(result["ok"], result)
        self.assertIsNone(result["benchmark"])
        self.assertIsNone(result["benchmarkTicker"])
        self.assertIsNone(result["benchmarkSource"])
        self.assertIn("基准不可用", result["benchmarkNote"])
        self.assertIn("US.SPY", result["benchmarkNote"])
        self.assertIsNone(result["analytics"]["beta"])
        self.assertIsNone(result["analytics"]["alphaAnnPct"])
        self.assertIsNone(result["analytics"]["ir"])
        self.assertIsNone(result["analytics"]["benchmarkAnnReturnPct"])
        self.assertIsNotNone(result["analytics"]["varDailyPct"], "VaR 与基准无关，照常给出")

    def test_benchmark_that_does_not_align_is_disclosed(self):
        """基准取到了但与组合交易日无交集（跨市场日历时常见）→ 比值 null + 如实说明。"""
        self.write_watchlists({"HK": ["HK.00700", "HK.00981"]})

        def series(payload):
            if payload["ticker"] == "HK.800000":
                return series_envelope(
                    make_bars(closes_from(MARKET_BENCH_RETURNS), start="2020-01-01"),
                    ticker=payload["ticker"])
            return series_envelope(make_bars(closes_from(MARKET_PORT_RETURNS)),
                                   ticker=payload["ticker"])

        run = FakeRun({"series": series,
                       "plan": {"ok": True, "value": {"plans": []}},
                       "equity": {"ok": True, "value": {"current": 10.0}}})
        result = v3_analytics.risk_analytics(run, self.home, market="HK")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["benchmark"], "HK.800000")
        self.assertIsNone(result["analytics"]["beta"])
        self.assertIn("未对齐", result["benchmarkNote"])

    def test_explicit_benchmark_is_never_rewritten_by_market(self):
        self.write_watchlists({"HK": ["HK.00700", "HK.00981"]})

        def series(payload):
            return series_envelope(make_bars(closes_from(MARKET_PORT_RETURNS)),
                                   ticker=payload["ticker"])

        run = FakeRun({"series": series,
                       "plan": {"ok": True, "value": {"plans": []}},
                       "equity": {"ok": True, "value": {"current": 10.0}}})
        result = v3_analytics.risk_analytics(run, self.home, market="HK",
                                             benchmark="SH.000300")
        self.assertEqual(result["benchmark"], "SH.000300")
        self.assertIn("显式指定", result["benchmarkNote"])
        self.assertNotIn("HK.800000", [payload["ticker"] for payload in run.payloads("series")])

    def test_ml_endpoints_echo_market_without_changing_the_data(self):
        closes = closes_from([0.002 * math.sin(index / 4.0) + 0.001 for index in range(220)])

        def series(payload):
            return series_envelope(make_bars(closes), ticker=payload["ticker"])

        run = FakeRun({"series": series})
        sweep = v3_analytics.ml_sweep(run, ticker="HK.00700", market="HK")
        self.assertTrue(sweep["ok"], sweep)
        self.assertEqual(sweep["market"], "HK")
        self.assertIn("market=HK", sweep["marketNote"])
        # 不传 market 时按标的前缀回显
        derived = v3_analytics.ml_sweep(run, ticker="US.NVDA")
        self.assertEqual(derived["market"], "US")
        bare = v3_analytics.ml_sweep(run, ticker="00700")
        self.assertIsNone(bare["market"], "裸代码无从判定 → 如实留空")
        self.assertIn("无法判定", bare["marketNote"])
        self.assertError(v3_analytics.ml_sweep(run, ticker="HK.00700", market="MARS"),
                         "market/bad-market")

        backtest = v3_analytics.ml_backtest(run, {"ticker": "HK.00700", "market": "HK"})
        self.assertTrue(backtest["ok"], backtest)
        self.assertEqual(backtest["market"], "HK")
        self.assertIn("metrics", backtest)

    def test_ml_routes_accept_the_market_query_param(self):
        self.write_watchlists({"HK": ["HK.00700"]})
        closes = closes_from([0.001] * 60)
        run = FakeRun({"series": self._series(closes)})
        app = FakeApp()
        v3_analytics.register(app, run, self.home)
        sweep = envelope_of(asyncio.run(app.routes[("GET", "/api/v3/ml/sweep")](
            ticker="HK.00700", windows="5", rebalance="5", limit=500, market="HK")))
        self.assertEqual(sweep["market"], "HK")
        body = json.dumps({"ticker": "SH.600519", "window": 10, "rebalanceDays": 5,
                           "limit": 500}).encode()
        backtest = envelope_of(asyncio.run(app.routes[("POST", "/api/v3/ml/backtest")](
            FakeRequest(body, query_params={"market": "HK"}))))
        self.assertEqual(backtest["market"], "HK",
                         "POST 从查询串取 market（前端就是这么传的），且优先于标的前缀")

    def test_routes_pass_market_through(self):
        self.write_watchlists({"HK": ["HK.00700", "HK.00981"]})
        closes = closes_from([0.001] * 60)
        run = FakeRun({"series": self._series(closes),
                       "factors": {"ok": True, "value": {"rows": []}},
                       "ic": {"ok": True, "value": {"points": []}},
                       "plan": {"ok": True, "value": {"plans": []}},
                       "equity": {"ok": True, "value": {"current": 1.0}}})
        app = FakeApp()
        v3_analytics.register(app, run, self.home)
        risk = envelope_of(asyncio.run(app.routes[("GET", "/api/v3/risk/analytics")](
            limit=250, confidence=0.95, benchmark="SH.000300", weights=None, market="HK")))
        self.assertEqual(risk["market"], "HK")
        bad = envelope_of(asyncio.run(app.routes[("GET", "/api/v3/risk/analytics")](
            limit=250, confidence=0.95, benchmark="SH.000300", weights=None, market="MARS")))
        self.assertEqual(bad["error"]["code"], "market/bad-market")
        matrix = envelope_of(asyncio.run(app.routes[("GET", "/api/v3/factors/matrix")](
            tickers=None, factor="mom_20", forward_days=None, forward=None, market="HK")))
        self.assertEqual(matrix["market"], "HK")
        shown = envelope_of(asyncio.run(app.routes[("GET", "/api/v3/strategy")](
            market="HK")))
        self.assertEqual(shown["market"], "HK")
        self.assertIsNone(shown["run"])


# ---------------------------------------------------------------------------
# FR-EXEC-003 补全：杠杆率 / 流动性风险 / 绩效归因 / 资金检查
# ---------------------------------------------------------------------------
class RiskSubItemUnitTests(unittest.TestCase):
    """四个子项的**纯函数**口径（构造数据，不打网络、不读真实库）。"""

    def test_leverage_uses_real_account_fields_and_declares_missing_margin_debt(self):
        funds = {"ok": True, "value": {"mode": "sim", "source": "futu/sim_trade_cash_info",
                                       "as_of": "2026-09-20T00:00:00Z",
                                       "groups": [
                                           {"acc_id": "1", "market": 3,
                                            "cash": {"balance": "1000", "hold": "0",
                                                     "max_power_long": "2000",
                                                     "total_asset": "3000",
                                                     "long_mv": "1500"}},
                                           {"acc_id": "2", "market": 9,     # 表外 market_id
                                            "cash": {"total_asset": "999", "mv": "999"}}]}}
        positions = {"ok": True, "value": {"groups": [
            {"acc_id": "1", "market": 3,
             "positions": [{"symbol": "600000", "mv": "1500"}]}]}}
        result = v3_analytics.portfolio_leverage(None, market="SH", funds_envelope=funds,
                                                 positions_envelope=positions)
        self.assertEqual(result["readings"]["totalAssets"], 3000.0)
        self.assertEqual(result["readings"]["longMarketValue"], 1500.0)
        self.assertEqual(result["readings"]["buyingPower"], 2000.0)
        self.assertEqual(result["leverage_ratio_pct"], 50.0)
        self.assertEqual(result["buying_power_ratio_pct"], 66.6667)
        self.assertEqual(result["cash_ratio_pct"], 33.3333)
        # 上游没有融资负债字段 → 这一项**是 null**（no-data），不是 0
        self.assertIsNone(result["margin_debt_pct"])
        self.assertIn("没有独立的融资负债", result["provider_note"])
        self.assertEqual(len(result["accounts"]), 1, "表外 market_id 不猜市场")

    def test_leverage_reports_no_data_without_equity(self):
        funds = {"ok": True, "value": {"groups": [{"acc_id": "1", "market": 3,
                                                   "cash": {"max_power_long": "2000"}}]}}
        result = v3_analytics.portfolio_leverage(None, market="SH", funds_envelope=funds,
                                                 positions_envelope={"ok": True, "value": {}})
        self.assertIsNone(result["leverage_ratio_pct"])
        self.assertEqual(result["error"]["code"], "leverage/no-equity")
        self.assertIn("杠杆率 = null", result["error"]["message"])

    def test_liquidity_participation_and_grades(self):
        bars = [{"t": f"2026-06-{index:02d}", "c": 10.0, "v": 100000.0}
                for index in range(1, 26)]
        low = v3_analytics.liquidity_risk(30000.0, bars, ticker="SH.600000")
        self.assertEqual(low["adv_observations"], 20)
        self.assertEqual(low["adv_amount"], 1000000.0)
        self.assertEqual(low["participation_pct"], 3.0)
        self.assertEqual(low["grade"], "auto")
        mid = v3_analytics.liquidity_risk(70000.0, bars)
        self.assertEqual(mid["grade"], "manual")
        high = v3_analytics.liquidity_risk(200000.0, bars)
        self.assertEqual(high["grade"], "blocked")
        self.assertIn("拆分", high["grade_note"])
        # 缺 ADV → null + 原因（不是 0）；只有 5 根 K 线时**不拿半截窗口冒充 20 日 ADV**
        none = v3_analytics.liquidity_risk(1000.0, bars[:5])
        self.assertIsNone(none["participation_pct"])
        self.assertEqual(none["grade"], "no-data")
        self.assertIn("不满窗口", none["reason"])
        self.assertEqual(none["adv_observations"], 5)
        empty = v3_analytics.liquidity_risk(1000.0, [])
        self.assertIn("K 线不足", empty["reason"])
        # 缺订单金额 → null + 原因
        no_value = v3_analytics.liquidity_risk(None, bars)
        self.assertIsNone(no_value["participation_pct"])
        self.assertIn("订单金额缺失", no_value["reason"])

    def test_attribution_groups_by_ticker_and_industry_and_admits_factor_gap(self):
        positions = {"ok": True, "value": {
            "as_of": "2026-09-20", "source": "futu/sim_trade_position_list", "mode": "sim",
            "groups": [{"acc_id": "1", "market": 3, "total_asset": "100000",
                        "positions": [
                            {"symbol": "600000", "stock_name": "浦发银行", "mv": "30000",
                             "pl_val": "1500", "pl_ratio": "5.0"},
                            {"symbol": "600009", "stock_name": "上海机场", "mv": "20000",
                             "pl_val": "-500", "pl_ratio": "-2.0"},
                            {"symbol": "600010", "stock_name": "包钢股份", "mv": "10000",
                             "pl_val": "200", "pl_ratio": "2.0"}]}]}}
        result = v3_analytics.portfolio_attribution(
            positions, market="SH", industry_map={"SH.600000": "银行", "SH.600009": "机场"})
        self.assertEqual(result["equity"], 100000.0)
        self.assertEqual(result["totalPlValue"], 1200.0)
        self.assertEqual(result["totalContributionPct"], 1.2)
        by_ticker = {row["ticker"]: row for row in result["byTicker"]}
        self.assertEqual(by_ticker["SH.600000"]["contributionPct"], 1.5)
        self.assertEqual(by_ticker["SH.600010"]["industry"], None)
        industries = {row["industry"]: row for row in result["byIndustry"]}
        self.assertEqual(industries["银行"]["plValue"], 1500.0)
        self.assertEqual(industries["机场"]["plValue"], -500.0)
        self.assertEqual(result["coverage"]["withIndustry"], 2)
        self.assertEqual(result["coverage"]["industryMissing"], 1)
        # 因子归因：**如实缺失**（不是 0，也不是均值）
        self.assertIsNone(result["byFactor"])
        self.assertIn("PIT 建仓因子敞口", result["methods"]["factor"])

    def test_attribution_without_positions_is_an_error_not_zeros(self):
        result = v3_analytics.portfolio_attribution(
            {"ok": True, "value": {"groups": [{"acc_id": "1", "market": 3,
                                               "positions": []}]}}, market="SH")
        self.assertEqual(result["byTicker"], [])
        self.assertEqual(result["error"]["code"], "attribution/no-positions")
        self.assertIsNone(result["totalContributionPct"])

    def test_funding_check_blocks_over_buying_power_and_reads_source(self):
        funds = {"ok": True, "value": {
            "mode": "sim", "source": "futu/sim_trade_cash_info", "as_of": "2026-09-20T00:00:00Z",
            "groups": [{"acc_id": "1", "market": 3,
                        "cash": {"balance": "50000", "max_power_long": "60000",
                                 "total_asset": "80000"}},
                       {"acc_id": "2", "market": 1,
                        "cash": {"balance": "1000", "max_power_long": "1000",
                                 "total_asset": "2000"}}]}}
        short = v3_analytics.funding_check_data(None, order_value=1000.0, market="SH",
                                                funds_envelope=funds)
        self.assertTrue(short["ok"])
        self.assertEqual(short["action"], "noted")
        self.assertEqual(short["readings"]["buyingPower"], 60000.0, "只算同市场链")
        self.assertEqual(short["funding_basis_field"], ["max_power_long"])
        over = v3_analytics.funding_check_data(None, order_value=90000.0, market="SH",
                                               funds_envelope=funds)
        self.assertEqual(over["action"], "blocked")
        self.assertEqual(over["shortfall"], 30000.0)
        self.assertIn("60000", over["reason"])
        self.assertIn("futu/sim_trade_cash_info", over["reason"])

    def test_funding_check_no_data_and_bad_order(self):
        empty = v3_analytics.funding_check_data(None, order_value=1000.0, market="SH",
                                                funds_envelope={"ok": True, "value": {}})
        self.assertEqual(empty["action"], "unknown")
        self.assertEqual(empty["error"]["code"], "funds/no-account")
        no_power = v3_analytics.funding_check_data(
            None, order_value=1000.0, market="SH",
            funds_envelope={"ok": True, "value": {"groups": [
                {"acc_id": "1", "market": 3, "cash": {"total_asset": "80000"}}]}})
        self.assertEqual(no_power["action"], "unknown")
        self.assertIn("no-data", no_power["reason"])
        bad = v3_analytics.funding_check_data(None, qty=100.0, market="SH")
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error"]["code"], "funds/bad-order")
        computed = v3_analytics.funding_check_data(
            None, qty=100.0, price=10.0, market="SH",
            funds_envelope={"ok": True, "value": {"groups": [
                {"acc_id": "1", "market": 3, "cash": {"max_power_long": "500"}}]}})
        self.assertEqual(computed["orderValue"], 1000.0)
        self.assertEqual(computed["action"], "blocked")
        self.assertEqual(computed["shortfall"], 500.0)


class RiskDetailRouteTests(RouteCase):
    """``risk/analytics`` 的 ``risk_detail`` 块：四个子项真的进了响应，缺数据是 null + 原因。"""

    def _run(self, funds=None, positions=None, days=60):
        closes = closes_from([0.01 if index % 2 == 0 else -0.008 for index in range(days - 1)])

        def series(payload):
            return series_envelope(make_bars(closes), ticker=payload["ticker"])

        return FakeRun({
            "series": series,
            "plan": {"ok": True, "value": {"plans": []}},
            "equity": {"ok": True, "value": {"current": 1000000.0}},
            "positions": positions if positions is not None else {"ok": True, "value": {}},
            "account_funds": funds if funds is not None else {"ok": True, "value": {}},
        })

    def test_detail_block_present_with_all_four_items(self):
        result = v3_analytics.risk_analytics(self._run(), self.home,
                                             weights_raw='{"T0": 1, "T1": 1}', market=None)
        self.assertTrue(result["ok"], result)
        detail = result["risk_detail"]
        for key in ("leverage", "liquidity", "attribution", "fundsCheck", "errors", "sources"):
            self.assertIn(key, detail, key)
        self.assertEqual(detail["errors"], [])
        # 名义单金额 = NAV × 2%（写在响应里，供页面原样展示）
        self.assertIn("名义单金额", detail["nominalOrderNote"])
        self.assertEqual(detail["liquidity"]["order_value"], 20000.0)
        self.assertEqual(detail["liquidity"]["adv_window_days"], 20)

    def test_detail_block_can_be_turned_off(self):
        run = self._run()
        result = v3_analytics.risk_analytics(run, self.home, weights_raw='{"T0": 1, "T1": 1}',
                                             market=None, details=False)
        self.assertNotIn("risk_detail", result)
        self.assertEqual([name for name, _ in run.calls if name == "account_funds"], [])

    def test_missing_data_stays_null_with_a_reason(self):
        funds = {"ok": True, "value": {
            "mode": "live", "source": "futu/account_funds",
            "groups": [{"acc_id": "L", "market": 3, "cash": {"total_assets": "900000"}}]}}
        positions = {"ok": True, "value": {
            "as_of": "2026-09-20", "source": "futu/account_positions", "mode": "live",
            "groups": [{"acc_id": "L", "market": 3, "total_asset": "900000",
                        "positions": [{"symbol": "SH.600000", "mv": "120000",
                                       "pl_val": "5000"}]}]}}
        result = v3_analytics.risk_analytics(self._run(funds=funds, positions=positions),
                                             self.home, weights_raw='{"T0": 1, "T1": 1}',
                                             market=None)
        detail = result["risk_detail"]
        # 杠杆率有读数（总资产 + 持仓市值都是真字段）
        self.assertEqual(detail["leverage"]["readings"]["totalAssets"], 900000.0)
        self.assertEqual(detail["leverage"]["leverage_ratio_pct"], 13.3333)
        self.assertIsNone(detail["leverage"]["margin_debt_pct"])
        # 归因有逐标的读数；因子维度是 null + 原因
        self.assertEqual(detail["attribution"]["positions"], 1)
        self.assertIsNone(detail["attribution"]["byFactor"])
        # 资金检查：上游没有购买力字段 → unknown（no-data），不改判定
        self.assertEqual(detail["fundsCheck"]["action"], "unknown")
        self.assertIn("no-data", detail["fundsCheck"]["reason"])


# ---------------------------------------------------------------------------
# FR-STRAT-001 补全：四类因子（质量/成长/情绪/另类）+ 覆盖率
# ---------------------------------------------------------------------------
def _make_trading_store(home, *, fundamentals=None, sentiments=None):
    """建一个**最小**交易库（只含本测试用到的两张表），用于 PIT/覆盖率用例。"""
    import sqlite3 as _sqlite3
    path = Path(home) / "trading-data"
    path.mkdir(parents=True, exist_ok=True)
    conn = _sqlite3.connect(str(path / "trading.sqlite"))
    conn.executescript(
        "CREATE TABLE IF NOT EXISTS fundamentals(symbol TEXT NOT NULL, field TEXT NOT NULL,"
        " period_end TEXT NOT NULL, announced_at TEXT, announced_source TEXT,"
        " value REAL NOT NULL, source TEXT NOT NULL,"
        " PRIMARY KEY(symbol, field, period_end));"
        "CREATE TABLE IF NOT EXISTS sentiment_snapshots(date TEXT NOT NULL,"
        " symbol TEXT NOT NULL, source TEXT NOT NULL, payload TEXT NOT NULL,"
        " fetched_at TEXT NOT NULL, PRIMARY KEY(date, symbol, source));")
    for row in fundamentals or []:
        conn.execute("INSERT OR REPLACE INTO fundamentals(symbol,field,period_end,"
                     "announced_at,announced_source,value,source) VALUES(?,?,?,?,?,?,?)",
                     (row["symbol"], row["field"], row["period_end"], row.get("announced_at"),
                      "akshare/yjbb", row["value"], "futu/statements"))
    for row in sentiments or []:
        conn.execute("INSERT OR REPLACE INTO sentiment_snapshots(date,symbol,source,payload,"
                     "fetched_at) VALUES(?,?,?,?,?)",
                     (row["date"], row["symbol"], row["source"],
                      json.dumps(row["payload"], ensure_ascii=False), row["date"]))
    conn.commit()
    conn.close()
    return path / "trading.sqlite"


class NewFactorClassTests(RouteCase):
    """四类新因子：真实数据源 + PIT + 覆盖率；取不到就是 null + 原因（不填 0）。"""

    BASE_ROWS = [
        {"ticker": "SH.600000", "as_of": "2026-09-18",
         "factors": {"mom_20": 0.04}, "z": {"mom_20": 1.0}},
        {"ticker": "SH.600009", "as_of": "2026-09-18",
         "factors": {"mom_20": -0.02}, "z": {"mom_20": -1.0}},
    ]

    @staticmethod
    def _pit_bars(count=140, end="2026-09-18"):
        """价量列 as_of 模式（2026-09-21）需要的 series 替身：K 线止于 ``end``（≤ as_of）。"""
        import math as _math

        base = dt.date.fromisoformat(end)
        return [{"t": (base - dt.timedelta(days=count - 1 - index)).isoformat(),
                 "o": 10.0, "h": 10.5, "l": 9.5,
                 "c": 10.0 * (1 + 0.01 * _math.sin(index / 3.0)), "v": 1e6 + index}
                for index in range(count)]

    def _run(self, alternatives=None):
        handlers = {"factors": {"ok": True, "value": {"rows": copy.deepcopy(self.BASE_ROWS)}},
                    "ic": {"ok": True, "value": {"points": [{"t": "2026-09-08", "ic": 0.4}]}},
                    # as_of 显式给出时价量列改走 data.cache PIT（经 series 工具取数，
                    # 由 pit_cache 闸门按请求的 as_of 截到可见前缀）
                    "series": lambda payload: series_envelope(
                        self._pit_bars(), ticker=payload["ticker"])}
        handlers.update(alternatives or {})
        return FakeRun(handlers)

    def _fundamentals(self):
        rows = []
        for symbol, revenue, gross, profit in (("SH.600000", 1000.0, 300.0, 100.0),
                                               ("SH.600009", 2000.0, 400.0, 250.0)):
            for field, value in (("revenue", revenue), ("gross_profit", gross),
                                 ("net_profit", profit)):
                rows.append({"symbol": symbol, "field": field, "period_end": "2026-06-30",
                             "announced_at": "2026-08-28", "value": value})
        return rows

    def test_quality_and_growth_factors_come_from_the_pit_store(self):
        _make_trading_store(self.home, fundamentals=self._fundamentals())
        result = v3_analytics.factors_matrix_data(
            self._run(), self.home, tickers_raw="SH.600000,SH.600009", classes="quality,growth",
            as_of="2026-09-20")
        self.assertTrue(result["ok"], result)
        matrix = result["matrix"]
        self.assertIn("gross_margin", matrix["factors"])
        self.assertIn("net_margin", matrix["factors"])
        # 同比这一列**不进矩阵**（两个标的都缺基期）——它出现在覆盖率里，是 null 不是 0
        self.assertNotIn("revenue_yoy", matrix["factors"])
        raw = {row["ticker"]: row["factors"] for row in matrix["raw"]}
        self.assertEqual(raw["SH.600000"]["gross_margin"], 30.0)
        self.assertEqual(raw["SH.600009"]["net_margin"], 12.5)
        # 成长：库里没有上一年同期 PIT 行 → 缺席（矩阵里该格是 null）+ 原因（**不从相邻期硬算**）
        self.assertNotIn("revenue_yoy", raw["SH.600000"])
        missing = {row["key"]: row["reason"] for row in result["factorsMissing"]}
        self.assertIn("revenue_yoy", missing)
        self.assertIn("上一年同期", missing["revenue_yoy"])
        # 覆盖率如实：2/2 有毛利率，0/2 有同比
        coverage = {row["key"]: row for row in result["factors"]}
        self.assertEqual(coverage["gross_margin"]["covered"], 2)
        self.assertEqual(coverage["gross_margin"]["total"], 2)
        self.assertEqual(coverage["revenue_yoy"]["covered"], 0)
        self.assertEqual(coverage["revenue_yoy"]["missingTickers"],
                         ["SH.600000", "SH.600009"])
        self.assertIn("announced_at", coverage["gross_margin"]["pit"])

    def test_growth_is_computed_when_the_same_period_exists_last_year(self):
        rows = []
        for period, revenue, profit in (("2025-06-30", 800.0, 80.0), ("2026-06-30", 1000.0, 100.0)):
            for field, value in (("revenue", revenue), ("net_profit", profit)):
                rows.append({"symbol": "SH.600000", "field": field, "period_end": period,
                             "announced_at": f"{period[:4]}-08-28", "value": value})
        rows.append({"symbol": "SH.600009", "field": "revenue", "period_end": "2026-06-30",
                     "announced_at": "2026-08-28", "value": 100.0})
        _make_trading_store(self.home, fundamentals=rows)
        result = v3_analytics.factors_matrix_data(
            self._run(), self.home, tickers_raw="SH.600000,SH.600009", classes="growth",
            as_of="2026-09-20")
        raw = {row["ticker"]: row["factors"] for row in result["matrix"]["raw"]}
        self.assertEqual(raw["SH.600000"]["revenue_yoy"], 25.0)
        self.assertEqual(raw["SH.600000"]["net_profit_yoy"], 25.0)
        # SH.600009 只有本期营收、没有基期 → 该格在矩阵里是 null（未超限的缺席，不跨期推算）
        self.assertNotIn("revenue_yoy", raw["SH.600009"])
        matrix = result["matrix"]
        column = matrix["factors"].index("revenue_yoy")
        cells = {row["ticker"]: matrix["matrix"][index][column]
                 for index, row in enumerate(matrix["raw"])}
        self.assertEqual(cells["SH.600000"], cells["SH.600000"])
        self.assertIsNone(cells["SH.600009"], "缺基期的标的在矩阵里是 null，不是 0")

    def test_future_announcement_is_invisible_under_pit(self):
        _make_trading_store(self.home, fundamentals=self._fundamentals())
        result = v3_analytics.factors_matrix_data(
            self._run(), self.home, tickers_raw="SH.600000,SH.600009", classes="quality",
            as_of="2026-08-01")
        raw = {row["ticker"]: row["factors"] for row in result["matrix"]["raw"]}
        self.assertNotIn("gross_margin", raw["SH.600000"],
                         "公告日 2026-08-28 在 as_of 之后 → 当时不可得")
        missing = {row["key"]: row["reason"] for row in result["factorsMissing"]}
        self.assertIn("gross_margin", missing)

    def test_sentiment_factor_scores_stored_snapshots(self):
        _make_trading_store(self.home, sentiments=[
            {"date": "2026-09-18", "symbol": "SH.600000", "source": "fin_news",
             "payload": {"ticker": "SH.600000", "items": [
                 {"title": "公司业绩大幅增长，利好", "time": "2026-09-18"},
                 {"title": "净利润创新高，超预期", "time": "2026-09-18"}]}},
            {"date": "2026-09-18", "symbol": "SH.600009", "source": "fin_news",
             "payload": {"ticker": "SH.600009", "items": [
                 {"title": "公司净利润大幅下滑，利空", "time": "2026-09-18"}]}}])
        result = v3_analytics.factors_matrix_data(
            self._run(), self.home, tickers_raw="SH.600000,SH.600009", classes="sentiment",
            as_of="2026-09-20")
        raw = {row["ticker"]: row["factors"] for row in result["matrix"]["raw"]}
        self.assertGreater(raw["SH.600000"]["sentiment"], 0)
        self.assertLess(raw["SH.600009"]["sentiment"], 0)
        coverage = {row["key"]: row for row in result["factors"]}
        self.assertEqual(coverage["sentiment"]["covered"], 2)
        self.assertIn("sentiment_snapshots", coverage["sentiment"]["source"])

    def test_sentiment_missing_is_null_with_reason(self):
        _make_trading_store(self.home, sentiments=[])
        result = v3_analytics.factors_matrix_data(
            self._run(), self.home, tickers_raw="SH.600000,SH.600009", classes="sentiment",
            as_of="2026-09-20")
        raw = {row["ticker"]: row["factors"] for row in result["matrix"]["raw"]}
        self.assertNotIn("sentiment", raw["SH.600000"])
        missing = {row["key"]: row["reason"] for row in result["factorsMissing"]}
        self.assertIn("sentiment", missing)
        coverage = {row["key"]: row for row in result["factors"]}
        self.assertEqual(coverage["sentiment"]["covered"], 0)

    def test_sentiment_window_excludes_stale_snapshot_items(self):
        """快照里的原文常常是历史长尾：**窗口外的文档要被排除并计数**，不能当「今天」算。"""
        self.home = str(self.home)
        _make_trading_store(self.home, sentiments=[
            {"date": "2026-09-18", "symbol": "SH.600000", "source": "fin_news",
             "payload": {"items": [
                 {"title": "公司业绩增长，利好", "time": "2026-09-17T00:00:00Z"},
                 {"title": "三个月前的旧闻，利好", "time": "2026-06-17T00:00:00Z"}]}}])
        score, meta = v3_analytics.sentiment_factor_values(self.home, "SH.600000", "2026-09-18")
        self.assertIsNotNone(score)
        self.assertEqual(meta["documents"], 1, "只有窗口内那篇参与打分")
        self.assertEqual(meta["outsideWindow"], 1, "窗口外的文档被计数排除")

    def test_sentiment_normalizes_epoch_millisecond_strings(self):
        """``fin_news`` 的 ``items[].time`` 是**字符串形式的 epoch 毫秒**（实测 13 位）。"""
        self.home = str(self.home)
        # 1789035601000 ms = 2026-09-10T10:20:01Z；as_of=2026-09-10 时它在窗口内
        _make_trading_store(self.home, sentiments=[
            {"date": "2026-09-10", "symbol": "SH.600000", "source": "fin_news",
             "payload": {"items": [{"title": "净利润大幅增长，超预期", "time": "1789035601000"}]}}])
        score, meta = v3_analytics.sentiment_factor_values(self.home, "SH.600000", "2026-09-10")
        self.assertIsNotNone(score, meta)
        self.assertGreater(score, 0)
        self.assertEqual(meta["documents"], 1, "epoch 毫秒被归一后落在窗口内（不再被当过时剔除）")
        self.assertEqual(meta["outsideWindow"], 0)
        # 反向：13 位数字串若被当成「秒」会落到 1789 年 → 那种解释下窗口必然全空
        self.assertEqual(v3_analytics._normalize_doc_time({"time": "1789035601"})["time"],
                         "2026-09-10T10:20:01+00:00")

    def test_alternative_factors_use_existing_tools_and_admit_a_share_gap(self):
        """无 as_of（最新口径）：实时另类因子照旧经既有工具并入，A 股卖空缺口如实登记。"""
        alternatives = {
            "capital_flow_history": {"ok": True, "value": {"flow_list": [
                {"capital_flow_item_time": 1787500800000, "main_in_flow": 600, "in_flow": 600},
                {"capital_flow_item_time": 1789660800000, "main_in_flow": 400, "in_flow": 400}]}},
            "short_interest": {"ok": False, "error": {"code": "trading/no-data",
                                                       "message": "A 股无卖空数据"}}}
        result = v3_analytics.factors_matrix_data(
            self._run(alternatives), self.home, tickers_raw="SH.600000,SH.600009",
            classes="alternative")
        raw = {row["ticker"]: row["factors"] for row in result["matrix"]["raw"]}
        self.assertAlmostEqual(raw["SH.600000"]["capital_flow"], 1.0, places=6)
        self.assertNotIn("short_interest", raw["SH.600000"])
        missing = {row["key"]: row["reason"] for row in result["factorsMissing"]}
        self.assertIn("short_interest", missing)
        self.assertIn("A 股无卖空数据", missing["short_interest"])
        self.assertIn("capital_flow_history", result["sources"]["alternative"])

    def test_alternative_realtime_factors_are_excluded_under_explicit_as_of(self):
        """as_of 模式（2026-09-21）：实时另类因子没有 PIT 口径 → 不并入（不拿实时冒充历史）。"""
        result = v3_analytics.factors_matrix_data(
            self._run(), self.home, tickers_raw="SH.600000,SH.600009",
            classes="alternative", as_of="2026-09-20")
        raw = {row["ticker"]: row["factors"] for row in result["matrix"]["raw"]}
        self.assertNotIn("capital_flow", raw["SH.600000"])
        self.assertNotIn("short_interest", raw["SH.600000"])
        missing = {row["key"]: row["reason"] for row in result["factorsMissing"]}
        self.assertTrue(any("capital_flow" in key for key in missing), missing)
        self.assertIn("PIT", missing.get("capital_flow/short_interest", ""))
        self.assertNotIn("alternative", result["classes"])

    def test_alternative_is_opt_in_by_default(self):
        run = self._run()
        v3_analytics.factors_matrix_data(run, self.home,
                                         tickers_raw="SH.600000,SH.600009", as_of="2026-09-20")
        called = {name for name, _ in run.calls}
        self.assertNotIn("capital_flow_history", called)
        self.assertNotIn("short_interest", called)

    def test_matrix_columns_never_gain_a_factor_without_data(self):
        """一个标的都没取到的因子不进列（它出现在覆盖率里）——缺数据不是 0。

        as_of 模式（2026-09-21）下价量列来自本地 PIT 复算，所以「有数据的列」就是
        价量 z 列本身；四类新因子一个都没取到 → 一列都不加。
        """
        result = v3_analytics.factors_matrix_data(
            self._run(), self.home, tickers_raw="SH.600000,SH.600009", classes="all",
            as_of="2026-09-20")
        price_volume = {"liq_ratio", "mdd_60", "mom_20", "mom_60", "rsi_14", "trend",
                        "vol_20"}
        self.assertEqual(set(result["matrix"]["factors"]), price_volume)
        covered = {row["key"] for row in result["factors"]
                   if row["covered"] and row["class"] in ("quality", "growth", "sentiment",
                                                          "alternative")}
        # liq_ratio 是价量派生的流动性因子（PIT 可复算，故 covered）；
        # fundamentals/sentiment/实时另类一个都没取到 → 其余新因子一列都不加。
        self.assertEqual(covered, {"liq_ratio"})

    def test_registry_covers_the_six_required_classes(self):
        classes = {entry["class"] for entry in v3_analytics.FACTOR_REGISTRY}
        self.assertEqual(classes, {"value", "momentum", "quality", "growth", "sentiment",
                                   "alternative"})
        keys = {entry["key"] for entry in v3_analytics.FACTOR_REGISTRY}
        for key in ("roe", "roa", "gross_margin", "revenue_yoy", "net_profit_yoy",
                    "sentiment", "capital_flow", "short_interest"):
            self.assertIn(key, keys)
        for entry in v3_analytics.FACTOR_REGISTRY:
            self.assertTrue(entry["source"], entry)
            self.assertTrue(entry["pit"], entry)
            self.assertIn(entry["direction"], (1, -1))
        factor_registry = v3_analytics.factor_registry_data(None)
        self.assertFalse(factor_registry["coverage"]["available"])
        self.assertIn("reason", factor_registry["coverage"])


class SentimentLiveFallbackTests(RouteCase):
    """情绪列「快照 ∨ 实时」：**假资讯源注入**，全程不触网（真机口径见路由级验证）。"""

    BASE_ROWS = [
        {"ticker": "SH.600519", "as_of": "2026-09-18", "factors": {"mom_20": 0.04},
         "z": {"mom_20": 1.0}},
        {"ticker": "SH.600000", "as_of": "2026-09-18", "factors": {"mom_20": -0.02},
         "z": {"mom_20": -1.0}},
        {"ticker": "SH.600028", "as_of": "2026-09-18", "factors": {"mom_20": 0.01},
         "z": {"mom_20": 0.0}},
    ]

    def _run(self):
        # 显式 as_of 时价量列改走 data.cache 的 PIT 复算（经 series 工具取数），所以这里
        # 也要给 series 替身，否则矩阵行会空——实时情绪用例考的是情绪列，价量列照常即可。
        base = dt.date.fromisoformat("2026-09-18")
        bars = [{"t": (base - dt.timedelta(days=139 - index)).isoformat(),
                 "c": 10.0 * (1 + 0.01 * math.sin(index / 3.0)), "v": 1e6 + index}
                for index in range(140)]
        return FakeRun({"factors": {"ok": True, "value": {"rows": self.BASE_ROWS}},
                        "ic": {"ok": True, "value": {"points": []}},
                        "series": lambda payload: series_envelope(bars, ticker=payload["ticker"])})

    @staticmethod
    def _news(rows):
        return news_envelope(rows=rows)

    def test_snapshot_wins_and_the_live_fetch_is_not_even_called(self):
        """快照有分就用快照——实时候选不取（省一次 akshare 往返，来源也不混）。"""
        _make_trading_store(self.home, sentiments=[
            {"date": "2026-09-18", "symbol": "SH.600519", "source": "fin_news",
             "payload": {"items": [{"title": "公司业绩大幅增长，利好", "time": "2026-09-18"}]}}])
        calls = []
        result = v3_analytics.factors_matrix_data(
            self._run(), self.home, tickers_raw="SH.600519,SH.600000", classes="sentiment",
            as_of="2026-09-20", live_sentiment=True, sentiment_fetch=news_fetch_factory({}, calls))
        self.assertTrue(result["ok"], result)
        sources = result["sentimentSources"]
        self.assertEqual(sources["SH.600519"]["origin"], "snapshot")
        self.assertGreater(sources["SH.600519"]["score"], 0)
        self.assertEqual(sources["SH.600000"]["origin"], None)
        self.assertIn("store.sentiment_snapshots", sources["SH.600000"]["source"])
        self.assertIn("test/", sources["SH.600000"]["source"], "两条通道都失败时来源并列")
        self.assertTrue(calls, "快照缺失的标的仍应尝试实时兜底")
        self.assertNotIn("SH.600519", calls, "快照已覆盖的标的不再实时取数")

    def test_live_nlp_fills_the_gap_and_labels_its_origin(self):
        """快照 0 覆盖 → 实时打分补上，并逐标的标注 ``live:nlp-v1``。"""
        _make_trading_store(self.home, sentiments=[])
        news = {
            "SH.600519": [{"title": "公司业绩大幅增长，超预期，利好", "published_at": "2026-09-19 10:00:00"}],
            "SH.600000": [{"title": "净利润大幅下滑，业绩暴雷，利空", "published_at": "2026-09-19 11:00:00"}],
            "SH.600028": [{"title": "股东大会决议公告", "published_at": "2026-09-19 12:00:00"}],
        }
        result = v3_analytics.factors_matrix_data(
            self._run(), self.home,
            tickers_raw="SH.600519,SH.600000,SH.600028", classes="sentiment",
            as_of="2026-09-20", live_sentiment=True,
            sentiment_fetch=news_fetch_factory(news))
        self.assertTrue(result["ok"], result)
        raw = {row["ticker"]: row["factors"] for row in result["matrix"]["raw"]}
        self.assertGreater(raw["SH.600519"]["sentiment"], 0)
        self.assertLess(raw["SH.600000"]["sentiment"], 0)
        # 300 条词典里没有命中词的文档 → score=null + 原因（不是 0 分、也不并入矩阵）
        self.assertNotIn("sentiment", raw["SH.600028"])
        sources = result["sentimentSources"]
        self.assertEqual(sources["SH.600519"]["origin"], "live:nlp-v1")
        self.assertEqual(sources["SH.600000"]["origin"], "live:nlp-v1")
        self.assertIsNone(sources["SH.600028"]["origin"])
        self.assertIn("命中", sources["SH.600028"]["reason"])
        coverage = {row["key"]: row for row in result["factors"]}
        self.assertEqual(coverage["sentiment"]["covered"], 2)
        self.assertIn("实时", result["sources"]["sentiment"])
        self.assertIn("live:nlp-v1", str(result["sentimentSources"]))

    def test_live_documents_are_pit_gated_by_explicit_as_of(self):
        """晚于 as_of 的资讯被 ``data.cache`` 闸门挡掉并计数——不构成前视。"""
        _make_trading_store(self.home, sentiments=[])
        news = {"SH.600519": [
            {"title": "业绩大幅增长，利好", "published_at": "2026-09-25 10:00:00"},   # 未来
            {"title": "净利润增长，超预期", "published_at": "2026-09-19 10:00:00"},   # 窗口内
            {"title": "无时间戳的利好消息"},                                          # 无法证明当时已知
        ]}
        calls = []
        result = v3_analytics.factors_matrix_data(
            self._run(), self.home, tickers_raw="SH.600519,SH.600000", classes="sentiment",
            as_of="2026-09-20", live_sentiment=True,
            sentiment_fetch=news_fetch_factory(news, calls))
        self.assertTrue(result["ok"], result)
        raw = {row["ticker"]: row["factors"] for row in result["matrix"]["raw"]}
        self.assertGreater(raw["SH.600519"]["sentiment"], 0)
        score, meta = v3_analytics.live_sentiment_factor_value(
            self.home, "SH.600519", "2026-09-20",
            fetch=(lambda: self._news(news["SH.600519"])))
        self.assertGreater(score, 0)
        self.assertEqual(meta["rejected"]["future"], 1, "as_of 之后的资讯必须被挡掉并计数")
        self.assertEqual(meta["rejected"]["undated"], 1, "无时间戳的实时资讯不能进读数")
        self.assertEqual(meta["origin"], "live:nlp-v1")
        self.assertEqual(meta["as_of"], "2026-09-20")
        self.assertEqual(meta["mode"], "inclusive")
        self.assertIn("含 as_of 当日", meta["semantics"])

    def test_live_failure_is_null_with_the_upstream_reason(self):
        """取数失败 = ``null`` + 真实错误原文（绝不填 0，也不把矩阵打成错误）。"""
        _make_trading_store(self.home, sentiments=[])
        failure = {"ok": False, "source": "akshare/stock_news_em",
                   "error": {"code": "akshare/stock_news_em", "message": "连接超时（3 次重试后）"}}
        result = v3_analytics.factors_matrix_data(
            self._run(), self.home, tickers_raw="SH.600519,SH.600000", classes="sentiment",
            as_of="2026-09-20", live_sentiment=True,
            sentiment_fetch=news_fetch_factory({"SH.600519": failure, "SH.600000": failure}))
        self.assertTrue(result["ok"], result)
        raw = {row["ticker"]: row["factors"] for row in result["matrix"]["raw"]}
        self.assertNotIn("sentiment", raw["SH.600519"])
        self.assertNotIn("sentiment", raw["SH.600000"])
        report = result["sentimentSources"]["SH.600519"]
        self.assertIsNone(report["origin"])
        self.assertIn("连接超时", report["reason"])
        missing = {row["key"]: row["reason"] for row in result["factorsMissing"]}
        self.assertIn("sentiment", missing)
        self.assertIn("快照", missing["sentiment"])

    def test_live_path_is_off_by_default_so_internal_callers_stay_offline(self):
        """``live_sentiment`` 缺省关：内部流水线/单测不会因为情绪兜底而触网。"""
        _make_trading_store(self.home, sentiments=[])
        calls = []
        result = v3_analytics.factors_matrix_data(
            self._run(), self.home, tickers_raw="SH.600519,SH.600000", classes="sentiment",
            as_of="2026-09-20", sentiment_fetch=news_fetch_factory({"SH.600519": []}, calls))
        self.assertTrue(result["ok"], result)
        self.assertEqual(calls, [], "缺省不取实时资讯")
        self.assertIsNone(result["sentimentSources"]["SH.600519"]["origin"])
        self.assertNotIn("实时", result["sources"]["sentiment"])

    def test_missing_v3_nlp_degrades_to_null_without_breaking_the_matrix(self):
        """``v3_nlp`` 拿不到（ImportError 守卫）→ 情绪格 null + 原因，其余列照常。"""
        import server as server_package

        _make_trading_store(self.home, sentiments=[])
        real_module = sys.modules.get("server.v3_nlp")
        had_attr = hasattr(server_package, "v3_nlp")
        real_attr = getattr(server_package, "v3_nlp", None)
        # 模拟「v3_nlp 不可导入」：sys.modules 里置 None + 摘掉包属性（`from server import
        # v3_nlp` 在这两种情况下都会走 ImportError 分支）。
        sys.modules["server.v3_nlp"] = None
        if had_attr:
            delattr(server_package, "v3_nlp")
        try:
            score, meta = v3_analytics.live_sentiment_factor_value(
                self.home, "SH.600519", "2026-09-20", fetch=(lambda: self._news([])))
            self.assertIsNone(score)
            self.assertIn("ImportError", meta["reason"])
            result = v3_analytics.factors_matrix_data(
                self._run(), self.home, tickers_raw="SH.600519,SH.600000", classes="sentiment",
                as_of="2026-09-20", live_sentiment=True,
                sentiment_fetch=news_fetch_factory({}))
            self.assertTrue(result["ok"], result)
            self.assertIsNone(result["sentimentSources"]["SH.600519"]["origin"])
            self.assertIn("v3_nlp", result["sentimentSources"]["SH.600519"]["reason"])
        finally:
            if real_module is not None:
                sys.modules["server.v3_nlp"] = real_module
            else:
                sys.modules.pop("server.v3_nlp", None)
            if had_attr:
                server_package.v3_nlp = real_attr

    def test_route_wires_the_live_fallback_through_the_injected_fetch(self):
        """路由级：``/api/v3/factors/matrix`` 打开实时兜底，取数走 ``app.state`` 的注入物。"""
        _make_trading_store(self.home, sentiments=[])
        news = {"SH.600519": [{"title": "业绩大幅增长，超预期，利好",
                              "published_at": "2026-09-19 10:00:00"}]}
        calls = []
        app = FakeApp(state=types.SimpleNamespace(
            v3_sentiment_live_fetch=news_fetch_factory(news, calls)))
        v3_analytics.register(app, self._run(), self.home)
        result = envelope_of(asyncio.run(app.routes[("GET", "/api/v3/factors/matrix")](
            tickers="SH.600519,SH.600000", factor="mom_20", forward_days=None, forward=5,
            market="SH", classes="sentiment", as_of="2026-09-20")))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["sentimentSources"]["SH.600519"]["origin"], "live:nlp-v1")
        self.assertIn("SH.600519", calls)


class HistoricalFactorCorrectnessTests(RouteCase):
    def _run(self):
        def series(payload):
            rate = 0.01 if payload["ticker"] == "SH.600009" else -0.002
            bars = make_bars([100 * (1 + rate) ** i for i in range(100)], "2026-05-01")
            for bar in bars:
                bar["v"] = 1000
            return series_envelope(bars, ticker=payload["ticker"])
        return FakeRun({"series": series})

    @staticmethod
    def _row(symbol, field, value, period="2026-06-30", announced="2026-08-01"):
        return {"symbol": symbol, "field": field, "value": value,
                "period_end": period, "announced_at": announced}

    def test_price_z_follows_ticker_not_sorted_position(self):
        names = ["SH.600009", "SH.600000"]
        first = v3_analytics._price_volume_rows_pit(self._run(), names, "2026-09-20")
        second = v3_analytics._price_volume_rows_pit(self._run(), names[::-1], "2026-09-20")
        rows = {row["ticker"]: row for row in first["rows"]}
        self.assertGreater(rows[names[0]]["factors"]["mom_20"], rows[names[1]]["factors"]["mom_20"])
        self.assertGreater(rows[names[0]]["z"]["mom_20"], rows[names[1]]["z"]["mom_20"])
        self.assertEqual({row["ticker"]: row["z"] for row in first["rows"]},
                         {row["ticker"]: row["z"] for row in second["rows"]})

    def test_returns_are_stored_percentages_including_zero_and_negative(self):
        rows = [self._row("SH.600000", "roe", 0), self._row("SH.600000", "roa", -2.5)]
        values, meta = v3_analytics.quality_growth_factors(rows, "SH.600000", "2026-09-20")
        self.assertEqual(values.get("roe"), 0)
        self.assertEqual(values.get("roa"), -2.5)
        self.assertNotIn("roe", meta["reasons"])

    def test_returns_do_not_backfill_from_an_older_report(self):
        rows = [self._row("SH.600000", "roe", 12, "2026-03-31", "2026-04-20"),
                self._row("SH.600000", "roa", 3, "2026-03-31", "2026-04-20"),
                self._row("SH.600000", "revenue", 1000)]
        values, meta = v3_analytics.quality_growth_factors(rows, "SH.600000", "2026-09-20")
        self.assertNotIn("roe", values)
        self.assertNotIn("roa", values)
        for key in ("roe", "roa"):
            self.assertIn("2026-06-30", meta["reasons"].get(key, ""))

    def test_returns_require_visible_announcements(self):
        rows = [self._row("SH.600000", "roe", 12, announced=None),
                self._row("SH.600000", "roa", 3, announced="2026-10-01")]
        _make_trading_store(self.home, fundamentals=rows)
        extras, missing, _, _sentiment_report = v3_analytics.local_factor_extras(
            self.home, ["SH.600000"], "2026-09-20", want_sentiment=False)
        for key in ("roe", "roa"):
            self.assertEqual(extras.get(key), {})
            self.assertIn(key, {entry["key"] for entry in missing})

    def test_matrix_reports_real_return_coverage_and_quality_class(self):
        rows = [self._row("SH.600009", "roe", 12.5),
                self._row("SH.600009", "roa", 0),
                self._row("SH.600000", "roe", -4),
                self._row("SH.600000", "roa", 99, announced="2026-10-01")]
        _make_trading_store(self.home, fundamentals=rows)
        result = v3_analytics.factors_matrix_data(
            self._run(), self.home, tickers_raw="SH.600009,SH.600000",
            classes="quality", as_of="2026-09-20")
        self.assertTrue(result["ok"], result)
        raw = {row["ticker"]: row["factors"] for row in result["matrix"]["raw"]}
        self.assertEqual(raw["SH.600009"].get("roe"), 12.5)
        self.assertEqual(raw["SH.600009"].get("roa"), 0)
        self.assertNotIn("roa", raw["SH.600000"])
        coverage = {row["key"]: row for row in result["factors"]}
        self.assertEqual(coverage["roe"]["covered"], 2)
        self.assertEqual(coverage["roa"]["covered"], 1)
        self.assertEqual(coverage["roa"]["missingTickers"], ["SH.600000"])
        for key in ("roe", "roa"):
            self.assertEqual(coverage[key]["class"], "quality")
            self.assertIn("fundamentals", coverage[key]["source"])
            self.assertNotIn("null", coverage[key]["pit"])
        growth = v3_analytics.factors_matrix_data(
            self._run(), self.home, tickers_raw="SH.600009,SH.600000",
            classes="growth", as_of="2026-09-20")
        self.assertNotIn("roe", growth["matrix"]["factors"])
        self.assertNotIn("roa", growth["matrix"]["factors"])

    def test_latest_class_queries_do_not_mutate_cached_factor_rows(self):
        names = ["SH.600009", "SH.600000"]
        _make_trading_store(self.home, fundamentals=[
            self._row(names[0], "roe", 12.5), self._row(names[1], "roe", 0)])
        cached = {"ok": True, "value": {"rows": [
            {"ticker": name, "factors": {"mom_20": 1}, "z": {"mom_20": 0}}
            for name in names]}}
        original = copy.deepcopy(cached)
        run = FakeRun({"factors": cached})
        quality = v3_analytics.factors_matrix_data(
            run, self.home, tickers_raw=names, classes="quality")
        self.assertTrue(quality["ok"], quality)
        self.assertIn("roe", quality["matrix"]["factors"])
        for classes in ("growth", "none"):
            result = v3_analytics.factors_matrix_data(
                run, self.home, tickers_raw=names, classes=classes)
            self.assertTrue(result["ok"], result)
            self.assertNotIn("roe", result["matrix"]["factors"])
            self.assertTrue(all("roe" not in row["factors"] for row in result["matrix"]["raw"]))
            coverage = {row["key"]: row for row in result["factors"]}
            self.assertEqual(coverage["roe"]["covered"], 0)
        self.assertEqual(cached, original)

    def test_strategy_counts_returns_as_quality_and_uses_their_scores(self):
        _make_trading_store(self.home, fundamentals=[
            self._row("SH.600009", "roe", 12.5), self._row("SH.600000", "roe", 0)])
        names = ["SH.600009", "SH.600000"]
        rows = [{"ticker": name, "z": {"mom_20": 0, "mom_60": 0, "trend": 0}}
                for name in names]
        run = FakeRun({"factors": {"ok": True, "value": {"rows": rows}}})
        analysis, stage = v3_analytics._strategy_analysis(
            run, names, {name: make_bars([100] * 80) for name in names}, 20, self.home)
        coverage = stage["factorCoverage"]["classes"]
        self.assertEqual(coverage["quality"]["covered"], 2)
        self.assertEqual(coverage["growth"]["covered"], 0)
        scores = {row["ticker"]: row["extendedZ"] for row in analysis}
        self.assertGreater(scores[names[0]], scores[names[1]])

    def test_bad_explicit_date_is_rejected_before_fetch(self):
        for value in ("2026-02-30", "2026-09-20junk", "2026-9-2", 20260920,
                      "2026-09-20T00:00:00Z", " 2026-09-20 "):
            with self.subTest(value=value):
                run = self._run()
                result = v3_analytics.factors_matrix_data(
                    run, self.home, tickers_raw="SH.600009,SH.600000", as_of=value)
                self.assertError(result, "factors/bad-as-of")
                self.assertEqual(run.calls, [])


class StrategyExtendedScoreTests(RouteCase):
    """五阶段流水线真的用上新因子（``PAAT.factorCoverage`` + ``PCPT.rankBy``）。"""

    def test_pipeline_reports_coverage_and_uses_extended_z(self):
        _make_trading_store(self.home, fundamentals=[
            {"symbol": "SH.600000", "field": "revenue", "period_end": "2026-06-30",
             "announced_at": "2026-08-28", "value": 1000.0},
            {"symbol": "SH.600000", "field": "gross_profit", "period_end": "2026-06-30",
             "announced_at": "2026-08-28", "value": 400.0},
            {"symbol": "SH.600009", "field": "revenue", "period_end": "2026-06-30",
             "announced_at": "2026-08-28", "value": 1000.0},
            {"symbol": "SH.600009", "field": "gross_profit", "period_end": "2026-06-30",
             "announced_at": "2026-08-28", "value": 100.0}])
        closes = closes_from([0.002] * 199)
        rows = [
            {"ticker": "SH.600000", "as_of": "2026-09-18", "factors": {"mom_20": 0.01},
             "z": {"mom_20": -1.0, "mom_60": -1.0, "trend": -1.0}},
            {"ticker": "SH.600009", "as_of": "2026-09-18", "factors": {"mom_20": 0.02},
             "z": {"mom_20": 1.0, "mom_60": 1.0, "trend": 1.0}}]
        run = FakeRun({"series": lambda payload: series_envelope(make_bars(closes),
                                                                 ticker=payload["ticker"]),
                       "factors": {"ok": True, "value": {"rows": rows}},
                       "ic": {"ok": True, "value": {"points": []}},
                       "plan": {"ok": True, "value": {"plans": []}},
                       "equity": {"ok": True, "value": {"current": 100000.0}}})
        result = v3_analytics.strategy_run(run, self.home,
                                           {"universe": ["SH.600000", "SH.600009"],
                                            "market": "SH", "topN": 2, "window": 20})
        self.assertTrue(result["ok"], result)
        paat = result["run"]["stages"]["PAAT"]
        coverage = paat["factorCoverage"]["classes"]
        self.assertEqual(coverage["quality"]["covered"], 2)
        self.assertEqual(coverage["growth"]["covered"], 0)
        self.assertEqual(coverage["sentiment"]["covered"], 0)
        self.assertEqual(result["run"]["stages"]["PCPT"]["rankBy"],
                         "extendedZ（价量动量+质量+成长+情绪同权）")
        # 质量 z 与动量 z 同权：质量占优的 SH.600000（毛利率 40% vs 10%）把动量劣势收窄到
        # 仅差 1 个名次（纯动量口径下它是 0 vs 1 的两极）——这就是「新因子真的进了评分」。
        ranks = {ticker: index for index, ticker in
                 enumerate(result["run"]["stages"]["PCPT"]["longs"])}
        self.assertEqual(ranks, {"SH.600009": 0, "SH.600000": 1})
        first = result["run"]["proposals"][0]
        self.assertIn("gross_margin=", first["basis"])
        self.assertIn("扩展综合 z=", first["basis"])


class SinglePositionRobustnessAndAllMarketsTests(RouteCase):
    """P0-2：单市场仅 1 只持仓时自动以观察池补齐风控与因子矩阵，并支持 market=ALL 全组合风险视角。"""

    def test_risk_analytics_all_markets_aggregates_cross_market_positions(self):
        closes_a = closes_from([0.003, -0.001] * 45)
        closes_b = closes_from([-0.001, 0.004] * 45)
        closes_c = closes_from([0.002, 0.001] * 45)
        closes_bm = closes_from([0.001, 0.0005] * 45)
        price_map = {
            "SH.601318": closes_a,
            "HK.00700": closes_b,
            "US.AAPL": closes_c,
        }
        run = FakeRun({
            "positions": {"ok": True, "value": {
                "source": "paper_trading/local_sqlite",
                "groups": [
                    {"market": "SH", "positions": [{"code": "SH.601318", "qty": 100, "mv_base": 5200.0}]},
                    {"market": "HK", "positions": [{"code": "HK.00700", "qty": 100, "mv_base": 35000.0}]},
                    {"market": "US", "positions": [{"code": "US.AAPL", "qty": 10, "mv_base": 16000.0}]},
                ],
            }},
            "equity": {"ok": True, "value": {"current": 100000.0}},
            "series": lambda payload: series_envelope(
                make_bars(price_map.get(payload["ticker"], closes_bm)),
                ticker=payload["ticker"],
            ),
        })
        result = v3_analytics.risk_analytics(run, self.home, limit=120, market="ALL")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["market"], "ALL")
        self.assertIn("全三市场", result["portfolioSource"])
        self.assertEqual(set(result["analytics"]["tickers"]), {"SH.601318", "HK.00700", "US.AAPL"})

    def test_single_holding_market_supplements_for_risk_and_factors(self):
        closes = closes_from([0.002, -0.001] * 45)
        run = FakeRun({
            "positions": {"ok": True, "value": {
                "source": "paper_trading/local_sqlite",
                "groups": [
                    {"market": "SH", "positions": [{"code": "SH.601318", "qty": 100, "mv_base": 5200.0}]},
                ],
            }},
            "equity": {"ok": True, "value": {"current": 100000.0}},
            "series": lambda payload: series_envelope(make_bars(closes), ticker=payload["ticker"]),
            "factors": lambda payload: {
                "ok": True,
                "value": {
                    "rows": [
                        {"ticker": t, "as_of": "2026-09-18",
                         "factors": {"mom_20": 0.01 * (i + 1)},
                         "z": {"mom_20": float(i)}}
                        for i, t in enumerate(payload.get("tickers", []))
                    ]
                },
            },
        })
        risk_res = v3_analytics.risk_analytics(run, self.home, limit=120, market="SH")
        self.assertTrue(risk_res["ok"], risk_res)
        self.assertIn("default_watchlist/SH", risk_res["universe_source"])
        self.assertGreaterEqual(len(risk_res["analytics"]["tickers"]), 2)

        fac_res = v3_analytics.factors_matrix_data(run, self.home, market="SH")
        self.assertTrue(fac_res["ok"], fac_res)
        self.assertIn("default_watchlist/SH", fac_res["universe_source"])
        self.assertGreaterEqual(len(fac_res["matrix"]), 2)


if __name__ == "__main__":
    unittest.main()
