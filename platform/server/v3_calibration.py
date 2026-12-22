"""决策档案与事后校准闭环（Decision Calibration）：替代松散的 ``memory.md``。

把单大脑综合分析的每次结构化结论（标的、评级、参考入场价、**失效条件价**、核心论点、
数据完整度评分、关联 ``dossier_id``）落入 SQLite ``decision_calibration`` 表，
并在 T+5 / T+20 交易日后基于真实日 K 线自动计算：

  * 实际 T+5 / T+20 收益率；
  * 期间是否击穿 ``invalidation_price``（失效条件命中检验）；
  * 按评级统计的历史方向胜率与平均收益（无样本时显式返回 ``None``，不伪造胜率）。

只读研究/归档层：不触发任何下单或策略启用。
"""
from __future__ import annotations

import asyncio
import math
import uuid
from datetime import datetime, timezone

from fastapi import Request
from fastapi.responses import JSONResponse

from server import v3_db, v3_dossier, v3_universe

__all__ = [
    "VALID_RATINGS",
    "evaluate_pending_decisions",
    "list_calibration",
    "record_decision",
    "register",
]

VALID_RATINGS = ("Buy", "Overweight", "Hold", "Underweight", "Sell")

_RATING_DIRECTION = {
    "Buy": 1,
    "Overweight": 1,
    "Hold": 0,
    "Underweight": -1,
    "Sell": -1,
}


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe_float(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def record_decision(home, payload):
    """登记一条单大脑结构化决策记录进 ``decision_calibration``。"""
    if not isinstance(payload, dict):
        return {"ok": False, "error": {"code": "calibration/bad-args", "message": "请求体需为 JSON 对象"}}

    raw_ticker = str(payload.get("ticker") or "").strip()
    if not raw_ticker:
        return {"ok": False, "error": {"code": "calibration/bad-args", "message": "ticker 必填"}}
    norm_ticker, norm_market = v3_dossier._normalize_ticker_and_market(raw_ticker, payload.get("market"))

    rating = str(payload.get("rating") or "").strip()
    if rating not in VALID_RATINGS:
        return {"ok": False, "error": {
            "code": "calibration/bad-rating",
            "message": f"rating 需为 {', '.join(VALID_RATINGS)} 之一",
        }}

    entry_price = _safe_float(payload.get("entry_price"))
    invalidation_price = _safe_float(payload.get("invalidation_price"))
    coverage_score = _safe_float(payload.get("coverage_score"))
    as_of = str(payload.get("as_of") or _utc_now()[:10]).strip()[:10]
    created_at = _utc_now()
    decision_id = str(payload.get("id") or f"DEC-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}")

    record = {
        "id": decision_id,
        "decision_id": decision_id,
        "dossier_id": str(payload.get("dossier_id") or "").strip() or None,
        "ticker": norm_ticker,
        "market": norm_market,
        "rating": rating,
        "entry_price": entry_price,
        "invalidation_price": invalidation_price,
        "invalidation_rule": str(payload.get("invalidation_rule") or "").strip() or None,
        "thesis": str(payload.get("thesis") or "").strip()[:2000],
        "risks": payload.get("risks") if isinstance(payload.get("risks"), list) else [],
        "coverage_score": coverage_score,
        "as_of": as_of,
        "created_at": created_at,
        "status": "pending",
        "t5_return": None,
        "t20_return": None,
        "invalidated": 0,
        "evaluated_at": None,
        "evaluation_source": None,
    }
    try:
        v3_db.init_db(home)
        v3_db.append_event(home, "decision_calibration", record)
    except Exception as error:  # noqa: BLE001
        return {"ok": False, "error": {"code": "calibration/db-failed", "message": str(error)[:240]}}

    return {"ok": True, "record": record, "source": "v3_db/decision_calibration", "as_of": created_at}


def _bar_num(bar, *keys):
    for k in keys:
        v = _safe_float(bar.get(k))
        if v is not None:
            return v
    return None


def _evaluate_one(record, bars):
    """用真实日 K 线计算该条决策在 as_of 之后的 T+5 / T+20 实际收益与失效触发。"""
    as_of = str(record.get("as_of") or record.get("created_at") or "")[:10]
    if not as_of or not bars:
        return None
    ordered = sorted(
        [b for b in bars if isinstance(b, dict) and _bar_num(b, "close", "c") is not None],
        key=lambda b: str(b.get("date") or b.get("time") or b.get("t") or "")[:10],
    )
    future = [b for b in ordered if str(b.get("date") or b.get("time") or b.get("t") or "")[:10] > as_of]
    if not future:
        return None

    base_price = _safe_float(record.get("entry_price"))
    if base_price is None or base_price <= 0:
        prior = [b for b in ordered if str(b.get("date") or b.get("time") or b.get("t") or "")[:10] <= as_of]
        base_price = _bar_num(prior[-1], "close", "c") if prior else _bar_num(future[0], "close", "c")
    if base_price is None or base_price <= 0:
        return None

    t5_ret = None
    t20_ret = None
    if len(future) >= 5:
        c5 = _bar_num(future[4], "close", "c")
        if c5 is not None:
            t5_ret = round((c5 / base_price - 1.0) * 100.0, 2)
    if len(future) >= 20:
        c20 = _bar_num(future[19], "close", "c")
        if c20 is not None:
            t20_ret = round((c20 / base_price - 1.0) * 100.0, 2)

    inv_price = _safe_float(record.get("invalidation_price"))
    direction = _RATING_DIRECTION.get(record.get("rating"), 0)
    invalidated = 0
    if inv_price is not None and direction != 0:
        window = future[:20]
        for bar in window:
            lo = _bar_num(bar, "low", "l") or _bar_num(bar, "close", "c")
            hi = _bar_num(bar, "high", "h") or _bar_num(bar, "close", "c")
            if direction > 0 and lo is not None and lo <= inv_price:
                invalidated = 1
                break
            if direction < 0 and hi is not None and hi >= inv_price:
                invalidated = 1
                break

    status = "evaluated_t20" if t20_ret is not None else ("evaluated_t5" if t5_ret is not None else "pending")
    return {
        "entry_price": round(base_price, 4),
        "t5_return": t5_ret,
        "t20_return": t20_ret,
        "invalidated": invalidated,
        "status": status,
        "evaluated_at": _utc_now(),
    }


def evaluate_pending_decisions(v3_run, home, *, ticker=None):
    """对尚未完成 T+20 回填的决策按真实日 K 线批量回填。"""
    try:
        v3_db.init_db(home)
        rows = v3_db.list_events(home, "decision_calibration", limit=200)
    except Exception as error:  # noqa: BLE001
        return {"ok": False, "error": {"code": "calibration/db-failed", "message": str(error)[:240]}}

    want_ticker = str(ticker or "").strip().upper()
    pending = [
        r for r in rows
        if isinstance(r, dict)
        and r.get("status") != "evaluated_t20"
        and (not want_ticker or str(r.get("ticker") or "").upper() == want_ticker)
    ]

    bars_cache = {}
    updated = 0
    skipped = 0
    errors = []

    for rec in pending:
        sym = str(rec.get("ticker") or "").upper()
        if sym not in bars_cache:
            env = v3_run("series", {"ticker": sym, "period": "1d", "limit": 240})
            if isinstance(env, dict) and env.get("ok"):
                val = env.get("value") or {}
                bars_cache[sym] = (val.get("bars") or val.get("rows") or [], val.get("source") or "series")
            else:
                bars_cache[sym] = ([], None)
                errors.append({"ticker": sym, "error": (env or {}).get("error") if isinstance(env, dict) else "series failed"})

        bars, source = bars_cache[sym]
        patch = _evaluate_one(rec, bars)
        if patch is None:
            skipped += 1
            continue
        merged = dict(rec)
        merged.update(patch)
        merged["evaluation_source"] = source
        try:
            v3_db.append_event(home, "decision_calibration", merged)
            updated += 1
        except Exception as error:  # noqa: BLE001
            errors.append({"decision_id": rec.get("id"), "error": str(error)[:200]})

    return {
        "ok": True,
        "checked": len(pending),
        "updated": updated,
        "skipped": skipped,
        "errors": errors,
        "source": "v3_db/decision_calibration + quantwb/series",
        "as_of": _utc_now(),
    }


def list_calibration(home, *, ticker=None, market=None, limit=50):
    """查询决策校准台账 + 聚合胜率统计（无样本字段如实为 None）。"""
    try:
        cap = max(1, min(int(limit or 50), 200))
    except (TypeError, ValueError):
        cap = 50
    try:
        v3_db.init_db(home)
        rows = v3_db.list_events(home, "decision_calibration", limit=200)
    except Exception as error:  # noqa: BLE001
        return {"ok": False, "error": {"code": "calibration/db-failed", "message": str(error)[:240]}}

    want_ticker = str(ticker or "").strip().upper()
    want_market = v3_universe.normalize_market(market) if str(market or "").strip() else None

    items = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if want_ticker and str(row.get("ticker") or "").upper() != want_ticker:
            continue
        if want_market and str(row.get("market") or "").upper() != want_market:
            continue
        items.append(row)

    eval_t5 = [r for r in items if _safe_float(r.get("t5_return")) is not None]
    eval_t20 = [r for r in items if _safe_float(r.get("t20_return")) is not None]

    def _hit_rate(subset, field):
        directional = [r for r in subset if _RATING_DIRECTION.get(r.get("rating"), 0) != 0]
        if not directional:
            return None
        wins = sum(1 for r in directional if _RATING_DIRECTION[r["rating"]] * float(r[field]) > 0)
        return round(wins / len(directional), 4)

    def _avg(subset, field):
        vals = [_safe_float(r.get(field)) for r in subset]
        vals = [v for v in vals if v is not None]
        return round(sum(vals) / len(vals), 2) if vals else None

    invalidated_count = sum(1 for r in items if int(r.get("invalidated") or 0) == 1)
    summary = {
        "total": len(items),
        "evaluated_t5": len(eval_t5),
        "evaluated_t20": len(eval_t20),
        "t5_hit_rate": _hit_rate(eval_t5, "t5_return"),
        "t20_hit_rate": _hit_rate(eval_t20, "t20_return"),
        "avg_t5_return_pct": _avg(eval_t5, "t5_return"),
        "avg_t20_return_pct": _avg(eval_t20, "t20_return"),
        "invalidated_count": invalidated_count,
    }
    return {
        "ok": True,
        "summary": summary,
        "items": items[:cap],
        "source": "v3_db/decision_calibration",
        "as_of": _utc_now(),
    }


def register(app, v3_run, home):
    """注册 ``/api/v3/calibration`` 及其记录/回填动作端点。"""

    @app.get("/api/v3/calibration")
    async def v3_calibration(ticker: str = "", market: str = "", limit: int = 50):
        result = await asyncio.to_thread(
            list_calibration, home,
            ticker=ticker or None, market=market or None, limit=limit,
        )
        return JSONResponse(status_code=200, content=result)

    @app.post("/api/v3/calibration/record")
    async def v3_calibration_record(request: Request):
        try:
            body = await request.json()
        except Exception as error:  # noqa: BLE001
            return JSONResponse(status_code=200, content={
                "ok": False, "error": {"code": "calibration/bad-json", "message": str(error)[:200]},
            })
        result = await asyncio.to_thread(record_decision, home, body)
        return JSONResponse(status_code=200, content=result)

    @app.post("/api/v3/calibration/evaluate")
    async def v3_calibration_evaluate(request: Request):
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        ticker = body.get("ticker") if isinstance(body, dict) else None
        result = await asyncio.to_thread(evaluate_pending_decisions, v3_run, home, ticker=ticker)
        return JSONResponse(status_code=200, content=result)
