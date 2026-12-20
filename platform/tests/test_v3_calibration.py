"""v3_calibration 单元测试：决策登记、T+5/T+20 真实K线回填与诚实胜率汇总。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

_SERVER = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "server"))
if _SERVER not in sys.path:
    sys.path.insert(0, _SERVER)

import v3_calibration  # noqa: E402
import v3_db  # noqa: E402


def _series_after_entry(closes: list[float] | None = None) -> list[dict]:
    closes = closes or [100.0 + i * 1.0 for i in range(25)]
    out = []
    for i, c in enumerate(closes):
        day = i + 1
        out.append({
            "date": f"2026-01-{day:02d}",
            "open": c,
            "high": c + 1.0,
            "low": c - 1.0,
            "close": c,
            "volume": 100000,
        })
    return out


class CalibrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name
        self.app = FastAPI()

        bars = _series_after_entry()

        def fake_v3_run(endpoint, params=None):
            if endpoint == "series":
                return {"ok": True, "value": {"source": "akshare", "bars": bars}}
            return {"ok": False, "error": {"code": "stub", "message": "not stubbed"}}

        v3_calibration.register(self.app, fake_v3_run, self.home)
        self.client = TestClient(self.app)

    def tearDown(self):
        self.tmp.cleanup()

    def test_empty_calibration_returns_honest_none(self):
        res = self.client.get("/api/v3/calibration")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["summary"]["total"], 0)
        self.assertIsNone(body["summary"]["t5_hit_rate"])
        self.assertIsNone(body["summary"]["t20_hit_rate"])

    def test_record_and_evaluate_buy_hit_and_invalidation(self):
        r1 = self.client.post("/api/v3/calibration/record", json={
            "ticker": "SH.600519",
            "rating": "Buy",
            "entry_price": 100.0,
            "invalidation_price": 95.0,
            "as_of": "2026-01-01",
            "thesis": "基本面稳健且动量向上",
        })
        self.assertEqual(r1.status_code, 200)
        self.assertTrue(r1.json()["ok"])

        r2 = self.client.post("/api/v3/calibration/record", json={
            "ticker": "SH.600519",
            "rating": "Sell",
            "entry_price": 100.0,
            "invalidation_price": 105.0,
            "as_of": "2026-01-01",
            "thesis": "看空测试",
        })
        self.assertEqual(r2.status_code, 200)
        self.assertTrue(r2.json()["ok"])

        ev = self.client.post("/api/v3/calibration/evaluate", json={"ticker": "SH.600519"})
        self.assertEqual(ev.status_code, 200)
        ebody = ev.json()
        self.assertTrue(ebody["ok"])
        self.assertEqual(ebody["updated"], 2)

        res = self.client.get("/api/v3/calibration?ticker=SH.600519")
        s = res.json()["summary"]
        self.assertEqual(s["evaluated_t5"], 2)
        self.assertEqual(s["evaluated_t20"], 2)
        self.assertEqual(s["t5_hit_rate"], 0.5)
        self.assertEqual(s["t20_hit_rate"], 0.5)
        self.assertEqual(s["invalidated_count"], 1)

    def test_invalid_rating_rejected(self):
        r = self.client.post("/api/v3/calibration/record", json={
            "ticker": "SH.600519",
            "rating": "AllIn",
        })
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["ok"])


if __name__ == "__main__":
    unittest.main()
