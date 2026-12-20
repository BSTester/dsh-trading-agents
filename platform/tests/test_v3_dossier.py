"""v3_dossier 单元测试：8 维证据包聚合、技术指标、覆盖率与跨维度冲突矩阵。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

_SERVER = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "server"))
if _SERVER not in sys.path:
    sys.path.insert(0, _SERVER)

import v3_db  # noqa: E402
import v3_dossier  # noqa: E402


def _make_bars(n: int = 80, start: float = 100.0, step: float = 0.8) -> list[dict]:
    bars = []
    for i in range(n):
        close = round(start + i * step, 4)
        bars.append({
            "date": f"2026-01-{(i % 28) + 1:02d}",
            "open": round(close - 0.3, 4),
            "high": round(close + 1.2, 4),
            "low": round(close - 1.1, 4),
            "close": close,
            "volume": 1_000_000 + i * 5000,
            "turnover": round(close * (1_000_000 + i * 5000), 2),
        })
    return bars


class MarketMetricsTests(unittest.TestCase):
    def test_compute_market_metrics_uptrend(self):
        bars = _make_bars(80, start=100.0, step=0.8)
        m = v3_dossier.compute_market_metrics(bars)
        self.assertIsInstance(m, dict)
        self.assertEqual(m["bar_count"], 80)
        self.assertEqual(m["trend_state"], "bullish")
        self.assertGreater(m["ret_20d_pct"], 0)
        self.assertGreater(m["rsi14"], 70)
        self.assertGreater(m["atr14"], 0)
        self.assertGreaterEqual(m["range_pos_60d"], 0.9)

    def test_compute_market_metrics_empty(self):
        self.assertIsNone(v3_dossier.compute_market_metrics([]))

    def test_compute_market_metrics_compact_ohlcv_keys(self):
        compact = [{"t": f"2026-01-{(i % 28) + 1:02d}", "o": 100 + i, "h": 102 + i, "l": 99 + i, "c": 101 + i, "v": 50000}
                   for i in range(65)]
        m = v3_dossier.compute_market_metrics(compact)
        self.assertIsInstance(m, dict)
        self.assertEqual(m["bar_count"], 65)
        self.assertEqual(m["trend_state"], "bullish")


class CoverageAndConflictTests(unittest.TestCase):
    def test_coverage_caps_when_critical_missing(self):
        dims = {
            "market": {"ok": False, "status": "missing"},
            "capital": {"ok": True, "status": "ok"},
            "fundamentals": {"ok": True, "status": "ok"},
            "quant": {"ok": True, "status": "ok"},
            "macro_events": {"ok": True, "status": "ok"},
            "news_sentiment": {"ok": True, "status": "ok"},
            "account_risk": {"ok": True, "status": "ok"},
            "history_calibration": {"ok": True, "status": "ok"},
        }
        cov = v3_dossier.compute_coverage(dims)
        self.assertIn("market", cov["missing_dimensions"])
        self.assertEqual(cov["confidence_cap"], "low")

    def test_conflict_matrix_detects_divergence_and_negative_events(self):
        dims = {
            "market": {
                "ok": True, "status": "ok",
                "data": {
                    "metrics": {
                        "trend_state": "bullish",
                        "ret_20d_pct": 12.5,
                        "vol_20d_ann": 0.52,
                        "atr14_pct": 0.045,
                        "range_60d_position": 0.96,
                    }
                },
            },
            "news_sentiment": {
                "ok": True, "status": "ok",
                "data": {
                    "sentiment": {
                        "score": -0.45,
                        "label": "negative",
                        "events": {
                            "by_type": [{"type": "监管处罚", "label": "监管处罚", "direction": "negative"}],
                        },
                    }
                },
            },
            "quant": {
                "ok": True, "status": "ok",
                "data": {"parts": {"ml_models": {"consensus": "bearish"}}},
            },
            "macro_events": {
                "ok": True, "status": "ok",
                "data": {"parts": {"calendar": {"is_open": False, "state": "closed"}}},
            },
            "capital": {"ok": True, "status": "ok", "data": {}},
            "fundamentals": {"ok": True, "status": "ok", "data": {}},
            "account_risk": {"ok": True, "status": "ok", "data": {}},
            "history_calibration": {"ok": True, "status": "ok", "data": {}},
        }
        cov = v3_dossier.compute_coverage(dims)
        conflicts = v3_dossier.compute_conflict_matrix(dims, cov)
        ids = {c["id"] for c in conflicts}
        self.assertIn("trend_vs_sentiment_bearish", ids)
        self.assertIn("negative_events_detected", ids)
        self.assertIn("ml_vs_momentum_bearish", ids)
        self.assertIn("high_volatility_sizing", ids)


class DossierEndpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name
        self.app = FastAPI()

        fake_bars = _make_bars(80)

        def fake_v3_run(endpoint, params=None):
            if endpoint == "series":
                return {"ok": True, "value": {"source": "akshare", "bars": fake_bars}}
            if endpoint == "capital_flow":
                return {"ok": True, "value": {"main_net": 120000}}
            if endpoint == "news":
                return {"ok": True, "value": {
                    "source": "akshare",
                    "items": [{"title": "业绩预增超预期，拟分红派现", "time": "2026-01-28"}],
                }}
            if endpoint == "risk":
                return {"ok": True, "value": {"max_position_pct": 0.2}}
            if endpoint == "positions":
                return {"ok": True, "value": {"accounts": []}}
            if endpoint == "snapshot":
                return {"ok": True, "value": {"mode": "sim", "reports": []}}
            if endpoint == "plan":
                return {"ok": True, "value": {}}
            return {"ok": False, "error": {"code": "stub/missing", "message": "not stubbed"}}

        v3_dossier.register(self.app, fake_v3_run, self.home)
        self.client = TestClient(self.app)

    def tearDown(self):
        self.tmp.cleanup()

    def test_dossier_endpoint_aggregates_and_persists(self):
        with mock.patch.object(v3_dossier.v3_sources, "financials_with_chain", return_value={
            "ok": True, "source": "akshare", "as_of": "2026-01-28", "statements": {"roe": 28.5},
        }), mock.patch.object(v3_dossier.v3_sources_ext, "fetch_northbound", return_value={
            "ok": True, "source": "akshare/northbound", "as_of": "2026-01-28", "summary": {"net": 50000},
        }):
            res = self.client.get("/api/v3/dossier?ticker=SH.600519&depth=quick")
            self.assertEqual(res.status_code, 200)
            body = res.json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["ticker"], "SH.600519")
            self.assertEqual(body["market"], "SH")
            self.assertEqual(set(body["dimensions"].keys()), set(v3_dossier.DIMENSIONS))
            self.assertGreater(body["coverage"]["score"], 0.6)
            self.assertTrue(str(body["dossier_id"]).startswith("DOS-"))

            listing = self.client.get("/api/v3/dossiers?ticker=SH.600519")
            self.assertEqual(listing.status_code, 200)
            lbody = listing.json()
            self.assertEqual(lbody["total"], 1)
            self.assertEqual(lbody["items"][0]["dossier_id"], body["dossier_id"])

            detail = self.client.get(f"/api/v3/dossiers/detail?id={body['dossier_id']}")
            self.assertEqual(detail.status_code, 200)
            dbody = detail.json()
            self.assertTrue(dbody["ok"])
            self.assertEqual(dbody["dossier"]["dossier_id"], body["dossier_id"])
            self.assertIn("dimensions", dbody["dossier"])

            missing = self.client.get("/api/v3/dossiers/detail?id=DOS-NONEXISTENT")
            self.assertEqual(missing.status_code, 200)
            self.assertFalse(missing.json()["ok"])

    def test_us_ticker_strips_prefix_for_sec_and_uses_peer_basket_for_factors(self):
        seen_factor_tickers = []
        seen_fin_ticker = []

        def spy_v3_run(endpoint, params=None):
            if endpoint == "series":
                return {"ok": True, "value": {"source": "stooq", "bars": _make_bars(80)}}
            if endpoint == "factors":
                seen_factor_tickers.append((params or {}).get("tickers"))
                return {"ok": True, "value": {"rows": [{"ticker": "US.NVDA", "momentum": 0.42}]}}
            if endpoint == "snapshot":
                return {"ok": True, "value": {"mode": "sim", "reports": []}}
            return {"ok": False, "error": {"code": "stub/missing", "message": "not stubbed"}}

        def spy_fin(sec, deps, v3_run, ticker, stmt, periods):
            seen_fin_ticker.append(ticker)
            return {"ok": True, "source": "sec/edgar", "as_of": "2026-01-28", "lines": [{"label": "Revenue", "value": 100}]}

        fake_rss = {
            "ok": True,
            "source": "yahoo/rss",
            "as_of": "2026-01-28T10:00:00+00:00",
            "rows": [{"title": "NVIDIA beats revenue estimates with strong AI demand", "published_at": "2026-01-28T10:00:00+00:00", "source": "yahoo/rss", "url": "https://finance.yahoo.com/news/1"}],
        }
        with mock.patch.object(v3_dossier.v3_sources, "financials_with_chain", side_effect=spy_fin), \
             mock.patch.object(v3_dossier, "_fetch_yahoo_rss_news", return_value=fake_rss):
            res = v3_dossier.build_dossier(spy_v3_run, self.home, ticker="US.NVDA", market="US", depth="quick", save=False)
            self.assertTrue(res["ok"])
            self.assertEqual(seen_fin_ticker, ["NVDA"])
            self.assertTrue(seen_factor_tickers)
            self.assertGreaterEqual(len(seen_factor_tickers[0]), 2)
            self.assertEqual(seen_factor_tickers[0][0], "US.NVDA")
            self.assertTrue(res["dimensions"]["fundamentals"]["ok"])
            self.assertTrue(res["dimensions"]["news_sentiment"]["ok"])
            self.assertIn("yahoo/rss", res["dimensions"]["news_sentiment"]["source"])
            self.assertIn("calendar", res["dimensions"]["macro_events"]["data"]["parts"])
            self.assertTrue(res["dimensions"]["macro_events"]["data"]["parts"]["calendar"].get("session"))


if __name__ == "__main__":
    unittest.main()
