"""全维证据聚合层（Evidence Dossier）：单大脑综合分析的确定性事实底座。

定位：取代多 Agent 角色扮演与串行猜工具，用一次并发调用拉齐标的分析所需的 **8 大维度**
真实数据，按仓库「数据诚实」纪律逐维标注 ``source`` / ``as_of`` / ``status`` / ``error``，
并在喂给 AI 综合大脑前由纯代码完成：

  1. **覆盖率统计（``coverage``）**：8 维中哪些可用、哪些降级、哪些缺失，并给出
     ``confidence_cap``（缺失关键维度时自动压低置信度上限）；
  2. **跨维度冲突与共振预计算（``conflict_matrix``）**：量价 vs 情绪背离、33 类负面事件
     预警、ML 模型 vs 动量分歧、高波动仓位约束、区间极端位置提示等；
  3. **可追溯落库（``v3_db.dossiers``）**：每次生成分配 ``dossier_id`` 落盘 SQLite，
     后续研报与事后校准（``v3_calibration``）按 ``dossier_id`` 关联。

只读研究层：绝不触发下单、改单、撤单、切模式或策略启用。
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import math
import time
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from fastapi import Request
from fastapi.responses import JSONResponse

from server import (
    v3_db,
    v3_market_calendar,
    v3_ml,
    v3_nlp,
    v3_sources,
    v3_sources_ext,
    v3_universe,
)

__all__ = [
    "DEPTHS",
    "DIMENSIONS",
    "build_dossier",
    "compute_conflict_matrix",
    "compute_coverage",
    "compute_market_metrics",
    "list_dossiers",
    "register",
]

DIMENSIONS = (
    "market",
    "capital",
    "fundamentals",
    "quant",
    "macro_events",
    "news_sentiment",
    "account_risk",
    "history_calibration",
)

DEPTHS = ("quick", "full")

_DEFAULT_TICKERS = {
    "SH": "SH.600519",
    "HK": "HK.00700",
    "US": "US.AAPL",
}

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


def _normalize_ticker_and_market(ticker, market=None):
    raw_market = v3_universe.normalize_market(market) if str(market or "").strip() else None
    raw_ticker = str(ticker or "").strip().upper()
    if not raw_ticker:
        target_market = raw_market or "SH"
        return _DEFAULT_TICKERS.get(target_market, "SH.600519"), target_market

    if "." in raw_ticker:
        prefix, rest = raw_ticker.split(".", 1)
        if prefix in ("SH", "SZ", "BJ", "HK", "US"):
            norm = f"{prefix}.{rest}"
            inferred = v3_universe.market_of_ticker(norm) or ("SH" if prefix in ("SH", "SZ", "BJ") else prefix)
            return norm, raw_market or inferred
        if rest in ("SH", "SZ", "BJ", "HK", "US"):
            norm = f"{rest}.{prefix}"
            inferred = v3_universe.market_of_ticker(norm) or ("SH" if rest in ("SH", "SZ", "BJ") else rest)
            return norm, raw_market or inferred

    if raw_ticker.isdigit():
        if len(raw_ticker) == 6:
            prefix = "SH" if raw_ticker.startswith(("5", "6", "9")) else "SZ"
            return f"{prefix}.{raw_ticker}", raw_market or "SH"
        if len(raw_ticker) <= 5:
            return f"HK.{raw_ticker.zfill(5)}", raw_market or "HK"

    if raw_ticker.isalpha():
        return f"US.{raw_ticker}", raw_market or "US"

    inferred = v3_universe.market_of_ticker(raw_ticker) or raw_market or "SH"
    return raw_ticker, inferred


def _bare_code(norm_ticker):
    return norm_ticker.split(".", 1)[1] if "." in norm_ticker else norm_ticker


def _bar_val(bar, *keys):
    for k in keys:
        v = _safe_float(bar.get(k))
        if v is not None:
            return v
    return None


def compute_market_metrics(bars):
    """纯算术：从日 K 序列提取量价微观结构指标（兼容 c/h/l/v 与 close/high/low/volume 两种口径）。"""
    rows = [b for b in (bars or []) if isinstance(b, dict) and _bar_val(b, "close", "c") is not None]
    if not rows:
        return None
    closes = [_bar_val(b, "close", "c") for b in rows]
    highs = [_bar_val(b, "high", "h") for b in rows]
    lows = [_bar_val(b, "low", "l") for b in rows]
    vols = [_bar_val(b, "volume", "v") for b in rows]
    latest = rows[-1]
    latest_close = closes[-1]
    prev_close = closes[-2] if len(closes) >= 2 else None
    change_pct = ((latest_close / prev_close - 1.0) * 100.0) if prev_close and prev_close > 0 else None

    def _ret(days):
        if len(closes) > days and closes[-1 - days] and closes[-1 - days] > 0:
            return round((latest_close / closes[-1 - days] - 1.0) * 100.0, 2)
        return None

    def _ma(days):
        if len(closes) >= days:
            return round(sum(closes[-days:]) / days, 4)
        return None

    ma5, ma20, ma60 = _ma(5), _ma(20), _ma(60)
    trend_state = "insufficient"
    if ma5 is not None and ma20 is not None:
        if ma60 is not None:
            if latest_close > ma20 > ma60:
                trend_state = "bullish"
            elif latest_close < ma20 < ma60:
                trend_state = "bearish"
            else:
                trend_state = "mixed"
        else:
            trend_state = "bullish" if latest_close > ma20 else "bearish"

    # ATR(14)
    trs = []
    for idx in range(1, len(rows)):
        h, l, pc = highs[idx], lows[idx], closes[idx - 1]
        if h is not None and l is not None and pc is not None:
            trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    atr14 = round(sum(trs[-14:]) / len(trs[-14:]), 4) if len(trs) >= 14 else None
    atr14_pct = round(atr14 / latest_close, 4) if atr14 is not None and latest_close > 0 else None

    # 20d annualized volatility
    rets = []
    for idx in range(max(1, len(closes) - 20), len(closes)):
        if closes[idx - 1] and closes[idx - 1] > 0:
            rets.append(closes[idx] / closes[idx - 1] - 1.0)
    vol_20d_ann = None
    if len(rets) >= 10:
        mean_r = sum(rets) / len(rets)
        var = sum((r - mean_r) ** 2 for r in rets) / max(1, len(rets) - 1)
        vol_20d_ann = round(math.sqrt(var) * math.sqrt(252.0), 4)

    # RSI(14)
    rsi14 = None
    if len(closes) >= 15:
        diffs = [closes[i] - closes[i - 1] for i in range(len(closes) - 14, len(closes))]
        gains = sum(d for d in diffs if d > 0) / 14.0
        losses = sum(-d for d in diffs if d < 0) / 14.0
        if losses == 0:
            rsi14 = 100.0 if gains > 0 else 50.0
        else:
            rs = gains / losses
            rsi14 = round(100.0 - 100.0 / (1.0 + rs), 2)

    # 60d range position
    window_closes = closes[-60:]
    hi60, lo60 = max(window_closes), min(window_closes)
    range_pos_60d = round((latest_close - lo60) / (hi60 - lo60), 4) if hi60 > lo60 else None

    valid_vols = [v for v in vols[-20:] if v is not None and v >= 0]
    avg_vol_20d = round(sum(valid_vols) / len(valid_vols), 2) if valid_vols else None
    avg_turnover_est = round(avg_vol_20d * latest_close, 2) if avg_vol_20d is not None else None

    as_of = str(latest.get("date") or latest.get("time") or latest.get("t") or "")[:10] or None
    return {
        "as_of": as_of,
        "bar_count": len(rows),
        "latest_close": round(latest_close, 4),
        "prev_close": round(prev_close, 4) if prev_close is not None else None,
        "change_pct": round(change_pct, 2) if change_pct is not None else None,
        "ret_5d_pct": _ret(5),
        "ret_20d_pct": _ret(20),
        "ret_60d_pct": _ret(60),
        "ma5": ma5,
        "ma20": ma20,
        "ma60": ma60,
        "trend_state": trend_state,
        "rsi14": rsi14,
        "atr14": atr14,
        "atr14_pct": atr14_pct,
        "vol_20d_ann": vol_20d_ann,
        "range_pos_60d": range_pos_60d,
        "high_60d": round(hi60, 4),
        "low_60d": round(lo60, 4),
        "avg_volume_20d": avg_vol_20d,
        "avg_turnover_20d_est": avg_turnover_est,
    }


def _dim_result(name, *, ok, status, source=None, as_of=None, summary="", data=None, error=None, ms=0):
    return {
        "dimension": name,
        "ok": bool(ok),
        "status": status,
        "source": source,
        "as_of": as_of,
        "summary": summary,
        "data": data,
        "error": error,
        "ms": round(float(ms), 1),
    }


def _collect_market(v3_run, norm_ticker, market, depth, ext_deps):
    t0 = time.monotonic()
    envelope = v3_run("series", {"ticker": norm_ticker, "period": "1d", "limit": 160})
    if not isinstance(envelope, dict) or not envelope.get("ok"):
        err = (envelope or {}).get("error") if isinstance(envelope, dict) else {"code": "market/failed", "message": "取数失败"}
        return _dim_result("market", ok=False, status="missing", error=err,
                           summary="日 K 线取数失败", ms=(time.monotonic() - t0) * 1000), []
    value = envelope.get("value") or {}
    bars = value.get("bars") or value.get("rows") or []
    metrics = compute_market_metrics(bars)
    if metrics is None:
        return _dim_result("market", ok=False, status="missing", source=value.get("source"),
                           error={"code": "market/empty", "message": "未返回有效日 K 线"},
                           summary="日 K 线为空", ms=(time.monotonic() - t0) * 1000), []

    quote = None
    quote_source = None
    if depth == "full" and market == "SH" and v3_sources_ext.a_share_public_code(norm_ticker):
        try:
            q = v3_sources_ext.fetch_a_share_quote(ext_deps, norm_ticker)
            if isinstance(q, dict) and q.get("ok"):
                quote = q
                quote_source = q.get("source")
        except Exception:  # noqa: BLE001
            quote = None
    elif depth == "full" and market in ("US", "HK"):
        try:
            ob = v3_run("rt_order_book", {"code": norm_ticker})
            if isinstance(ob, dict) and ob.get("ok") and ob.get("value"):
                val = ob["value"]
                row = val[0] if isinstance(val, list) and val else (val if isinstance(val, dict) else None)
                books = (row or {}).get("books") if isinstance(row, dict) else None
                book = books[0] if isinstance(books, list) and books else (row if isinstance(row, dict) else None)
                if isinstance(book, dict):
                    bids = (book.get("bid_list") or book.get("bids") or [])[:3]
                    asks = (book.get("ask_list") or book.get("asks") or [])[:3]
                    if bids or asks:
                        quote = {"bids": bids, "asks": asks, "exchange": book.get("exchange")}
                        quote_source = "futu/rt_order_book"
        except Exception:  # noqa: BLE001
            quote = None

    source = value.get("source") or "series"
    if quote_source:
        source = f"{source} + {quote_source}"
    summary = (
        f"最新收盘 {metrics['latest_close']}（{metrics['as_of'] or '—'}），"
        f"20 日涨跌 {metrics['ret_20d_pct'] if metrics['ret_20d_pct'] is not None else '—'}%，"
        f"趋势 {metrics['trend_state']}，RSI14={metrics['rsi14'] if metrics['rsi14'] is not None else '—'}"
    )
    data = {"metrics": metrics, "realtime_quote": quote}
    return _dim_result("market", ok=True, status="ok", source=source, as_of=metrics["as_of"],
                       summary=summary, data=data, ms=(time.monotonic() - t0) * 1000), bars


def _compact_capital_flow(val):
    if isinstance(val, dict) and isinstance(val.get("flow_list"), list) and len(val["flow_list"]) > 8:
        fl = val["flow_list"]
        out = {k: v for k, v in val.items() if k != "flow_list"}
        out["count"] = len(fl)
        out["first"] = fl[0]
        out["latest"] = fl[-1]
        out["tail"] = fl[-5:]
        return out
    return val


def _compact_short_interest(val):
    if isinstance(val, dict) and isinstance(val.get("items"), list) and len(val["items"]) > 6:
        items = val["items"]
        out = {k: v for k, v in val.items() if k != "items"}
        out["count"] = len(items)
        out["latest"] = items[0]
        out["recent"] = items[:6]
        return out
    return val


def _collect_capital(v3_run, norm_ticker, market, depth, ext_deps):
    t0 = time.monotonic()
    parts = {}
    sources = []
    errors = []

    cf = v3_run("capital_flow", {"code": norm_ticker})
    if isinstance(cf, dict) and cf.get("ok") and cf.get("value"):
        parts["capital_flow"] = _compact_capital_flow(cf.get("value"))
        sources.append("futu/capital_flow")
    elif isinstance(cf, dict) and cf.get("error"):
        errors.append({"part": "capital_flow", "error": cf["error"]})

    if market == "SH":
        try:
            nb = v3_sources_ext.fetch_northbound(ext_deps, limit=5)
            if isinstance(nb, dict) and nb.get("ok"):
                parts["northbound"] = {
                    "summary": nb.get("summary"),
                    "net_buy_disclosure": nb.get("net_buy_disclosure"),
                    "as_of": nb.get("as_of"),
                }
                sources.append(nb.get("source") or "akshare/northbound")
            elif isinstance(nb, dict) and nb.get("error"):
                errors.append({"part": "northbound", "error": nb["error"]})
        except Exception as error:  # noqa: BLE001
            errors.append({"part": "northbound", "error": {"code": "capital/northbound-failed", "message": str(error)[:200]}})

    if depth == "full" and market in ("HK", "US"):
        si = v3_run("short_interest", {"code": norm_ticker})
        if isinstance(si, dict) and si.get("ok") and si.get("value"):
            parts["short_interest"] = _compact_short_interest(si.get("value"))
            sources.append("futu/short_interest")
        elif isinstance(si, dict) and si.get("error"):
            errors.append({"part": "short_interest", "error": si["error"]})

    ms = (time.monotonic() - t0) * 1000
    if not parts:
        return _dim_result("capital", ok=False, status="missing",
                           error={"code": "capital/unavailable", "message": "资金流与北向/做空数据均不可用", "details": errors},
                           summary="资金面数据不可用", ms=ms)
    status = "ok" if not errors else "degraded"
    as_of = (parts.get("northbound") or {}).get("as_of") or _utc_now()
    summary = f"已获取 {', '.join(parts.keys())}" + (f"（缺 {len(errors)} 项）" if errors else "")
    return _dim_result("capital", ok=True, status=status, source=" + ".join(sources), as_of=as_of,
                       summary=summary, data={"parts": parts, "errors": errors}, ms=ms)


def _collect_fundamentals(v3_run, norm_ticker, base_deps, home=None, market="SH"):
    t0 = time.monotonic()
    query_ticker = _bare_code(norm_ticker) if market == "US" else norm_ticker
    try:
        sec = v3_sources.SecSource(base_deps, home=home or getattr(base_deps, "home", None))
        res = v3_sources.financials_with_chain(sec, base_deps, v3_run, query_ticker, "income", 4)
    except Exception as error:  # noqa: BLE001
        return _dim_result("fundamentals", ok=False, status="missing",
                           error={"code": "fundamentals/failed", "message": str(error)[:240]},
                           summary="财务基本面获取异常", ms=(time.monotonic() - t0) * 1000)
    ms = (time.monotonic() - t0) * 1000
    if not isinstance(res, dict) or not res.get("ok"):
        return _dim_result("fundamentals", ok=False, status="missing",
                           error=(res or {}).get("error") if isinstance(res, dict) else {"code": "fundamentals/unavailable", "message": "财务数据不可用"},
                           data={"chain": (res or {}).get("chain")} if isinstance(res, dict) else None,
                           summary="财务三表不可用", ms=ms)

    source = res.get("source") or res.get("used_source") or "financials"
    as_of = res.get("as_of") or _utc_now()
    lines = res.get("lines")
    statements = res.get("statements") or res.get("rows") or res.get("metrics") or {}
    compact = {}
    if isinstance(lines, list) and lines:
        compact["lines"] = lines[:8]
        line_names = [str(item.get("label") or item.get("tag") or "") for item in lines[:4] if isinstance(item, dict)]
        summary = f"已获取利润表 {len(lines)} 项（{', '.join(x for x in line_names if x)}；来源 {source}）"
    else:
        if isinstance(statements, dict):
            for k, v in statements.items():
                compact[k] = v[:6] if isinstance(v, list) else v
        elif isinstance(statements, list):
            compact["rows"] = statements[:8]
        summary = f"已获取财务数据（来源 {source}）"
    return _dim_result("fundamentals", ok=True, status="ok", source=source, as_of=as_of,
                       summary=summary, data={"statements": compact, "chain": res.get("chain"), "stale": res.get("stale")}, ms=ms)


_PEER_FALLBACKS = {
    "SH": ("SH.600519", "SH.600036", "SH.601318", "SH.600000"),
    "HK": ("HK.00700", "HK.09988", "HK.03690", "HK.00941"),
    "US": ("US.NVDA", "US.AAPL", "US.MSFT", "US.AMZN"),
}


def _factor_peer_basket(norm_ticker, market, home):
    """quantwb/factors 要求 2..8 只标的横截面，自动补齐同市场参考标的。"""
    peers = [norm_ticker]
    try:
        uni = v3_universe.resolve_universe(market, home=home)
        cand = uni.get("tickers") if isinstance(uni, dict) else (uni if isinstance(uni, list) else [])
    except Exception:  # noqa: BLE001
        cand = []
    for sym in list(cand or []) + list(_PEER_FALLBACKS.get(market, ())):
        code = str(sym or "").strip().upper()
        if code and code not in peers:
            peers.append(code)
        if len(peers) >= 4:
            break
    return peers


def _collect_quant(v3_run, norm_ticker, bars, depth, *, market="SH", home=None):
    t0 = time.monotonic()
    parts = {}
    sources = []
    errors = []

    peer_basket = _factor_peer_basket(norm_ticker, market, home)
    fac = v3_run("factors", {"tickers": peer_basket, "window": 120})
    if isinstance(fac, dict) and fac.get("ok") and fac.get("value"):
        fval = fac.get("value")
        parts["factors"] = {"basket": peer_basket, "snapshot": fval}
        sources.append("quantwb/factors")
    elif isinstance(fac, dict) and fac.get("error"):
        errors.append({"part": "factors", "error": fac["error"]})

    # 若有足够日 K，直接纯计算跑 ML 三模型样本外评估（无额外网络请求）
    if depth == "full" and bars and len(bars) >= 80:
        try:
            suite = v3_ml.run_model_suite({norm_ticker: bars}, window=20, horizon=5)
            raw_models = suite.get("models") or []
            compact_models = {}
            directions = []
            iterable = raw_models.items() if isinstance(raw_models, dict) else [
                (m.get("name") or f"m{i}", m) for i, m in enumerate(raw_models) if isinstance(m, dict)
            ]
            for name, m in iterable:
                metrics = m.get("metrics") if isinstance(m.get("metrics"), dict) else {}
                ic = _safe_float(metrics.get("ic") if metrics else m.get("ic"))
                hit = _safe_float(metrics.get("hit_rate") if metrics else m.get("hit_rate"))
                ann = _safe_float(metrics.get("long_short_ann_pct") if metrics else m.get("long_short_ann_pct"))
                pred = _safe_float((m.get("latest") or {}).get("pred") if isinstance(m.get("latest"), dict) else m.get("latest_pred"))
                if pred is not None and pred != 0:
                    directions.append(1 if pred > 0 else -1)
                elif ic is not None and ic != 0:
                    directions.append(1 if ic > 0 else -1)
                compact_models[name] = {
                    "impl": m.get("impl"),
                    "ic": ic,
                    "hit_rate": hit,
                    "long_short_ann_pct": ann,
                    "latest_pred": pred,
                }
            consensus = "neutral"
            if directions:
                s = sum(directions)
                consensus = "bullish" if s > 0 else ("bearish" if s < 0 else "split")
            parts["ml_models"] = {
                "as_of": suite.get("as_of"),
                "samples": suite.get("n_samples") or suite.get("samples"),
                "models": compact_models,
                "consensus": consensus,
                "notes": suite.get("notes"),
            }
            sources.append("v3_ml/lasso+gbdt+mlp")
        except Exception as error:  # noqa: BLE001
            errors.append({"part": "ml_models", "error": {"code": "ml/unavailable", "message": str(error)[:200]}})

    ms = (time.monotonic() - t0) * 1000
    if not parts:
        return _dim_result("quant", ok=False, status="missing",
                           error={"code": "quant/unavailable", "message": "因子与 ML 模型均不可用", "details": errors},
                           summary="量化信号不可用", ms=ms)
    status = "ok" if not errors else "degraded"
    ml_cons = (parts.get("ml_models") or {}).get("consensus")
    summary = f"已计算 {', '.join(parts.keys())}" + (f"（ML 共识：{ml_cons}）" if ml_cons else "")
    return _dim_result("quant", ok=True, status=status, source=" + ".join(sources), as_of=_utc_now(),
                       summary=summary, data={"parts": parts, "errors": errors}, ms=ms)


def _collect_macro_events(v3_run, home, norm_ticker, market, depth, ext_deps):
    t0 = time.monotonic()
    parts = {}
    sources = []
    errors = []

    try:
        cal = v3_market_calendar.calendar_payload(markets=market, home=home)
        if isinstance(cal, dict) and cal.get("ok"):
            markets_map = cal.get("markets") or {}
            parts["calendar"] = markets_map.get(market) or markets_map
            sources.append("v3_market_calendar")
    except Exception as error:  # noqa: BLE001
        errors.append({"part": "calendar", "error": {"code": "calendar/failed", "message": str(error)[:200]}})

    ev = v3_run("events", {"ticker": norm_ticker, "days": 90})
    if isinstance(ev, dict) and ev.get("ok") and ev.get("value"):
        parts["corporate_events"] = ev.get("value")
        sources.append("quantwb/events")
    elif isinstance(ev, dict) and ev.get("error"):
        errors.append({"part": "corporate_events", "error": ev["error"]})

    if depth == "full" and market == "SH":
        macro = {}
        for ind in ("cpi", "pmi"):
            try:
                m = v3_sources_ext.fetch_macro(ext_deps, ind, limit=3)
                if isinstance(m, dict) and m.get("ok"):
                    macro[ind] = {"latest": m.get("latest"), "source": m.get("source"), "caliber": m.get("caliber")}
            except Exception as error:  # noqa: BLE001
                errors.append({"part": f"macro_{ind}", "error": {"code": f"macro/{ind}", "message": str(error)[:200]}})
        if macro:
            parts["macro"] = macro
            sources.append("akshare/macro")

    ms = (time.monotonic() - t0) * 1000
    if not parts:
        return _dim_result("macro_events", ok=False, status="missing",
                           error={"code": "macro_events/unavailable", "message": "日历、事件与宏观均不可用", "details": errors},
                           summary="宏观与事件不可用", ms=ms)
    cal_obj = parts.get("calendar") if isinstance(parts.get("calendar"), dict) else {}
    session_state = cal_obj.get("label") or cal_obj.get("session") or "—"
    status = "ok" if not errors else "degraded"
    summary = f"市场时段 {session_state}，已取 {', '.join(parts.keys())}"
    return _dim_result("macro_events", ok=True, status=status, source=" + ".join(sources), as_of=_utc_now(),
                       summary=summary, data={"parts": parts, "errors": errors}, ms=ms)


def _yahoo_rss_symbol(norm_ticker, market):
    bare = _bare_code(norm_ticker)
    if market == "HK":
        trimmed = bare.lstrip("0") or "0"
        return f"{trimmed.zfill(4)}.HK"
    return bare


def _fetch_yahoo_rss_news(norm_ticker, market, limit=12, timeout=8.0):
    sym = _yahoo_rss_symbol(norm_ticker, market)
    url = f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={urllib.parse.quote(sym)}&region=US&lang=en-US"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (QuantBrain/1.0)"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    root = ET.fromstring(raw)
    rows = []
    for item in root.findall(".//item")[:limit]:
        title = (item.findtext("title") or "").strip()
        if not title:
            continue
        pub_raw = (item.findtext("pubDate") or "").strip()
        pub_iso = _utc_now()
        if pub_raw:
            try:
                pub_iso = parsedate_to_datetime(pub_raw).astimezone(timezone.utc).isoformat(timespec="seconds")
            except Exception:  # noqa: BLE001
                pub_iso = pub_raw
        rows.append({
            "title": title,
            "published_at": pub_iso,
            "source": "yahoo/rss",
            "url": (item.findtext("link") or "").strip(),
        })
    return {
        "ok": bool(rows),
        "source": "yahoo/rss",
        "as_of": rows[0]["published_at"] if rows else _utc_now(),
        "rows": rows,
        "error": None if rows else {"code": "yahoo/rss-empty", "message": f"Yahoo RSS 未返回 {sym} 资讯"},
    }


def _collect_news_sentiment(norm_ticker, market, base_deps):
    t0 = time.monotonic()
    bare = _bare_code(norm_ticker)
    try:
        if market == "SH":
            news_env = v3_sources.fetch_news(base_deps, bare, limit=12)
        else:
            news_env = _fetch_yahoo_rss_news(norm_ticker, market, limit=12)
    except Exception as error:  # noqa: BLE001
        return _dim_result("news_sentiment", ok=False, status="missing",
                           error={"code": "news/failed", "message": str(error)[:240]},
                           summary="个股资讯获取失败", ms=(time.monotonic() - t0) * 1000)
    ms = (time.monotonic() - t0) * 1000
    if not isinstance(news_env, dict) or not news_env.get("ok"):
        return _dim_result("news_sentiment", ok=False, status="missing",
                           error=(news_env or {}).get("error") if isinstance(news_env, dict) else {"code": "news/unavailable", "message": "资讯不可用"},
                           summary="个股资讯不可用", ms=ms)

    rows = news_env.get("rows") or []
    try:
        sent = v3_nlp.sentiment_report(lambda _sym, _lim: news_env, norm_ticker, limit=12)
    except Exception as error:  # noqa: BLE001
        sent = {"ok": False, "error": {"code": "nlp/failed", "message": str(error)[:200]}}

    score = sent.get("score") if isinstance(sent, dict) else None
    label = sent.get("label") if isinstance(sent, dict) else None
    events = (sent.get("events") or {}) if isinstance(sent, dict) else {}
    top_terms = (sent.get("top_terms") or [])[:8] if isinstance(sent, dict) else []
    headlines = [
        {"title": r.get("title"), "source": r.get("source"), "published_at": r.get("published_at") or r.get("time")}
        for r in rows[:8] if isinstance(r, dict)
    ]
    summary = f"资讯 {len(rows)} 条，NLP 情绪 {score if score is not None else '无命中'}（{label or '—'}）"
    return _dim_result("news_sentiment", ok=True, status="ok",
                       source=f"{news_env.get('source') or 'akshare/stock_news_em'} + {v3_nlp.METHOD}",
                       as_of=news_env.get("as_of") or _utc_now(),
                       summary=summary,
                       data={
                           "count": len(rows),
                           "headlines": headlines,
                           "sentiment": {
                               "score": score,
                               "label": label,
                               "coverage": sent.get("coverage") if isinstance(sent, dict) else None,
                               "top_terms": top_terms,
                               "events": events,
                           },
                       }, ms=ms)


def _collect_account_risk(v3_run, norm_ticker):
    t0 = time.monotonic()
    risk_env = v3_run("risk", {})
    pos_env = v3_run("positions", {})
    plan_env = v3_run("plan", {})
    snap_env = v3_run("snapshot", {})

    mode = None
    if isinstance(snap_env, dict) and snap_env.get("ok"):
        mode = (snap_env.get("value") or {}).get("mode")

    held = None
    pos_value = pos_env.get("value") if isinstance(pos_env, dict) and pos_env.get("ok") else None
    if isinstance(pos_value, dict):
        for group in (pos_value.get("accounts") or []):
            for row in (group.get("positions") or []):
                code = str(row.get("code") or row.get("ticker") or "").upper()
                if code == norm_ticker or _bare_code(code) == _bare_code(norm_ticker):
                    held = row
                    break

    risk_val = risk_env.get("value") if isinstance(risk_env, dict) and risk_env.get("ok") else None
    plan_val = plan_env.get("value") if isinstance(plan_env, dict) and plan_env.get("ok") else None
    ms = (time.monotonic() - t0) * 1000
    if mode is None and risk_val is None and pos_value is None:
        return _dim_result("account_risk", ok=False, status="missing",
                           error={"code": "account_risk/unavailable", "message": "账户与风控读数不可用"},
                           summary="账户与风控不可用", ms=ms)
    status = "ok" if pos_value is not None else "degraded"
    summary = f"模式 {mode or '未知'}，标的持仓 {'已持有' if held else '未持有/无读数'}"
    return _dim_result("account_risk", ok=True, status=status, source="quantwb/risk+positions+plan", as_of=_utc_now(),
                       summary=summary,
                       data={
                           "mode": mode,
                           "held_position": held,
                           "positions_available": pos_value is not None,
                           "risk_config": risk_val,
                           "plan_summary": {
                               "plan_id": (plan_val or {}).get("plan_id") if isinstance(plan_val, dict) else None,
                               "status": (plan_val or {}).get("status") if isinstance(plan_val, dict) else None,
                           },
                       }, ms=ms)


def _collect_history_calibration(v3_run, home, norm_ticker):
    t0 = time.monotonic()
    records = []
    try:
        all_rows = v3_db.list_events(home, "decision_calibration", limit=200)
        for row in all_rows:
            if isinstance(row, dict) and str(row.get("ticker") or "").upper() == norm_ticker:
                records.append(row)
    except Exception:  # noqa: BLE001
        records = []

    past_reports = []
    snap_env = v3_run("snapshot", {})
    if isinstance(snap_env, dict) and snap_env.get("ok"):
        for rpt in ((snap_env.get("value") or {}).get("reports") or []):
            if isinstance(rpt, dict) and str(rpt.get("ticker") or "").upper() == norm_ticker:
                past_reports.append({
                    "id": rpt.get("id") or rpt.get("run_id"),
                    "rating": rpt.get("rating"),
                    "created_at": rpt.get("created_at") or rpt.get("published_at"),
                })

    evaluated = [r for r in records if r.get("t5_return") is not None or r.get("t20_return") is not None]
    hits = 0
    for r in evaluated:
        direction = _RATING_DIRECTION.get(r.get("rating"), 0)
        ret = _safe_float(r.get("t5_return"))
        if direction != 0 and ret is not None and (direction * ret > 0):
            hits += 1
    hit_rate = round(hits / len(evaluated), 4) if evaluated else None

    ms = (time.monotonic() - t0) * 1000
    summary = (
        f"历史校准 {len(records)} 条（已回填 {len(evaluated)} 条，T+5 胜率 {f'{hit_rate * 100:.1f}%' if hit_rate is not None else '无样本'}），"
        f"既往研报 {len(past_reports)} 篇"
    )
    return _dim_result("history_calibration", ok=True, status="ok", source="v3_db/decision_calibration+snapshot", as_of=_utc_now(),
                       summary=summary,
                       data={
                           "calibration_count": len(records),
                           "evaluated_count": len(evaluated),
                           "t5_hit_rate": hit_rate,
                           "recent_decisions": records[:5],
                           "recent_reports": past_reports[:5],
                       }, ms=ms)


def compute_coverage(dimensions):
    """汇总 8 维数据覆盖率，并按关键维度缺失情况给出置信度上限。"""
    ok_dims = []
    degraded_dims = []
    missing_dims = []
    for name in DIMENSIONS:
        item = dimensions.get(name) or {}
        st = item.get("status")
        if st == "ok":
            ok_dims.append(name)
        elif st == "degraded":
            degraded_dims.append(name)
        else:
            missing_dims.append(name)
    total = len(DIMENSIONS)
    score = round((len(ok_dims) + 0.5 * len(degraded_dims)) / total, 4) if total else 0.0
    market_ok = "market" in ok_dims or "market" in degraded_dims
    usable = len(ok_dims) + len(degraded_dims)
    if not market_ok or usable < 3:
        cap = "low"
    elif usable >= 6 and "fundamentals" not in missing_dims:
        cap = "high"
    else:
        cap = "medium"
    return {
        "total": total,
        "ok": len(ok_dims),
        "degraded": len(degraded_dims),
        "missing": len(missing_dims),
        "score": score,
        "ok_dimensions": ok_dims,
        "degraded_dimensions": degraded_dims,
        "missing_dimensions": missing_dims,
        "confidence_cap": cap,
    }


def compute_conflict_matrix(dimensions, coverage):
    """确定性跨维度冲突与风险预警引擎（替代多空/风控辩论的客观输入）。"""
    items = []
    mkt = ((dimensions.get("market") or {}).get("data") or {}).get("metrics") or {}
    sent = ((dimensions.get("news_sentiment") or {}).get("data") or {}).get("sentiment") or {}
    quant_parts = ((dimensions.get("quant") or {}).get("data") or {}).get("parts") or {}
    ml_info = quant_parts.get("ml_models") or {}
    cal = ((dimensions.get("macro_events") or {}).get("data") or {}).get("parts") or {}

    trend = mkt.get("trend_state")
    sent_score = _safe_float(sent.get("score"))
    if trend == "bullish" and sent_score is not None and sent_score <= -0.2:
        items.append({
            "id": "trend_vs_sentiment_bearish",
            "severity": "warn",
            "kind": "divergence",
            "title": "技术趋势多头，但舆情情绪偏空",
            "detail": f"均线呈多头排列，但 NLP 情绪分为 {sent_score}（{sent.get('label')}），需核查近期利空是否尚未充分定价。",
        })
    elif trend == "bearish" and sent_score is not None and sent_score >= 0.25:
        items.append({
            "id": "trend_vs_sentiment_bullish",
            "severity": "info",
            "kind": "divergence",
            "title": "价格弱势下行，但近期舆情偏暖",
            "detail": f"均线偏空，但 NLP 情绪分为 {sent_score}（{sent.get('label')}），存在左侧反转或利好兑现分歧。",
        })

    # 33 类事件中的负面事件提示
    events_obj = sent.get("events") or {}
    neg_events = []
    if isinstance(events_obj, dict):
        for ev in (events_obj.get("by_type") or events_obj.get("summary") or []):
            if isinstance(ev, dict) and ev.get("direction") in ("negative", "bearish", -1):
                neg_events.append(ev.get("label") or ev.get("type"))
    if neg_events:
        items.append({
            "id": "negative_events_detected",
            "severity": "high",
            "kind": "risk",
            "title": "识别到负面资本市场事件",
            "detail": f"NLP 事件引擎命中负面类别：{', '.join(str(x) for x in neg_events[:5])}。",
        })

    # ML 共识 vs 20 日动量分歧
    ret20 = _safe_float(mkt.get("ret_20d_pct"))
    ml_cons = ml_info.get("consensus")
    if ret20 is not None and ml_cons in ("bullish", "bearish"):
        if ret20 > 3.0 and ml_cons == "bearish":
            items.append({
                "id": "ml_vs_momentum_bearish",
                "severity": "warn",
                "kind": "divergence",
                "title": "20 日动量走强，但 ML 三模型样本外共识偏空",
                "detail": f"近 20 日涨幅 {ret20}%，但 Lasso/GBDT/MLP 最新预测共识为 bearish，警惕短期均值回归。",
            })
        elif ret20 < -3.0 and ml_cons == "bullish":
            items.append({
                "id": "ml_vs_momentum_bullish",
                "severity": "info",
                "kind": "divergence",
                "title": "20 日动量回落，但 ML 三模型样本外共识偏多",
                "detail": f"近 20 日跌幅 {ret20}%，但 Lasso/GBDT/MLP 最新预测共识为 bullish。",
            })

    # 波动率与 ATR 仓位风险
    atr_pct = _safe_float(mkt.get("atr14_pct"))
    vol_ann = _safe_float(mkt.get("vol_20d_ann"))
    if (atr_pct is not None and atr_pct >= 0.04) or (vol_ann is not None and vol_ann >= 0.45):
        items.append({
            "id": "high_volatility_sizing",
            "severity": "warn",
            "kind": "risk",
            "title": "标的波动率偏高，需按波动率缩减仓位",
            "detail": f"ATR14 占比 {f'{atr_pct * 100:.2f}%' if atr_pct is not None else '—'}，20 日年化波动率 {f'{vol_ann * 100:.1f}%' if vol_ann is not None else '—'}。",
        })

    # 60 日价格区间极端位置
    rpos = _safe_float(mkt.get("range_pos_60d"))
    if rpos is not None and rpos >= 0.92:
        items.append({
            "id": "near_60d_high",
            "severity": "info",
            "kind": "positioning",
            "title": "接近 60 日区间上沿（追高风险）",
            "detail": f"当前收盘位于近 60 日区间 {rpos * 100:.1f}% 分位（高点 {mkt.get('high_60d')}），入场需注意盈亏比。",
        })
    elif rpos is not None and rpos <= 0.08:
        items.append({
            "id": "near_60d_low",
            "severity": "info",
            "kind": "positioning",
            "title": "接近 60 日区间下沿（承接/破位博弈位）",
            "detail": f"当前收盘位于近 60 日区间 {rpos * 100:.1f}% 分位（低点 {mkt.get('low_60d')}），需明确止损失效位。",
        })

    # 市场休市提示
    cal_info = cal.get("calendar") if isinstance(cal, dict) else None
    if isinstance(cal_info, dict) and cal_info.get("session") not in (None, "open"):
        items.append({
            "id": "market_not_open",
            "severity": "info",
            "kind": "timing",
            "title": f"当前市场非交易时段（{cal_info.get('session')}）",
            "detail": f"原因：{cal_info.get('label') or cal_info.get('reason') or '非连续交易时段'}；分析基准采用最近收盘价。",
        })

    # 关键维度缺失导致置信度封顶
    missing = coverage.get("missing_dimensions") or []
    critical_missing = [d for d in ("market", "fundamentals", "capital") if d in missing]
    if critical_missing:
        items.append({
            "id": "missing_critical_dimensions",
            "severity": "high" if "market" in critical_missing else "warn",
            "kind": "data_gap",
            "title": f"关键数据维度缺失（置信度上限={coverage.get('confidence_cap')}）",
            "detail": f"缺失维度：{', '.join(critical_missing)}",
        })

    return items


def build_dossier(v3_run, home, *, ticker="", market=None, depth="full", save=True,
                  base_deps=None, ext_deps=None):
    """并发拉齐 8 大维度并生成全维证据包（确定性、只读、可落库追溯）。"""
    t0 = time.monotonic()
    depth_norm = str(depth or "full").strip().lower()
    if depth_norm not in DEPTHS:
        return {"ok": False, "error": {"code": "dossier/bad-depth", "message": "depth 需为 quick 或 full"}}

    norm_ticker, norm_market = _normalize_ticker_and_market(ticker, market)
    base_deps = base_deps or v3_sources.Deps()
    ext_deps = ext_deps or v3_sources_ext.ExtDeps(base=base_deps)

    # 第 1 步先取 market（供 quant ML 复用 bars），同时并行启动其它不依赖 bars 的维度
    dimensions = {}
    bars = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=7) as pool:
        fut_market = pool.submit(_collect_market, v3_run, norm_ticker, norm_market, depth_norm, ext_deps)
        fut_capital = pool.submit(_collect_capital, v3_run, norm_ticker, norm_market, depth_norm, ext_deps)
        fut_fund = pool.submit(_collect_fundamentals, v3_run, norm_ticker, base_deps, home, norm_market)
        fut_macro = pool.submit(_collect_macro_events, v3_run, home, norm_ticker, norm_market, depth_norm, ext_deps)
        fut_news = pool.submit(_collect_news_sentiment, norm_ticker, norm_market, base_deps)
        fut_acct = pool.submit(_collect_account_risk, v3_run, norm_ticker)
        fut_hist = pool.submit(_collect_history_calibration, v3_run, home, norm_ticker)

        market_dim, bars = fut_market.result()
        dimensions["market"] = market_dim
        fut_quant = pool.submit(_collect_quant, v3_run, norm_ticker, bars, depth_norm, market=norm_market, home=home)

        dimensions["capital"] = fut_capital.result()
        dimensions["fundamentals"] = fut_fund.result()
        dimensions["macro_events"] = fut_macro.result()
        dimensions["news_sentiment"] = fut_news.result()
        dimensions["account_risk"] = fut_acct.result()
        dimensions["history_calibration"] = fut_hist.result()
        dimensions["quant"] = fut_quant.result()

    coverage = compute_coverage(dimensions)
    conflicts = compute_conflict_matrix(dimensions, coverage)
    created_at = _utc_now()
    as_of = ((dimensions.get("market") or {}).get("as_of")) or created_at[:10]
    dossier_id = f"DOS-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
    elapsed_ms = round((time.monotonic() - t0) * 1000, 1)

    record = {
        "ok": True,
        "id": dossier_id,
        "dossier_id": dossier_id,
        "ticker": norm_ticker,
        "market": norm_market,
        "depth": depth_norm,
        "as_of": as_of,
        "created_at": created_at,
        "elapsed_ms": elapsed_ms,
        "coverage_score": coverage["score"],
        "coverage": coverage,
        "conflict_matrix": conflicts,
        "dimensions": dimensions,
        "source": "platform/v3_dossier（8维确定性并发聚合，不含估算占位）",
    }

    persisted = False
    if save:
        try:
            v3_db.init_db(home)
            v3_db.append_event(home, "dossiers", record)
            persisted = True
        except Exception:  # noqa: BLE001
            persisted = False
    record["persisted"] = persisted
    return record


def list_dossiers(home, *, ticker=None, market=None, limit=20):
    """读取最近保存的全维证据包摘要。"""
    try:
        cap = max(1, min(int(limit or 20), 100))
    except (TypeError, ValueError):
        cap = 20
    try:
        v3_db.init_db(home)
        rows = v3_db.list_events(home, "dossiers", limit=200)
    except Exception as error:  # noqa: BLE001
        return {"ok": False, "error": {"code": "dossier/db-failed", "message": str(error)[:240]}}

    want_ticker = str(ticker or "").strip().upper()
    want_market = v3_universe.normalize_market(market) if str(market or "").strip() else None
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if want_ticker and str(row.get("ticker") or "").upper() != want_ticker:
            continue
        if want_market and str(row.get("market") or "").upper() != want_market:
            continue
        out.append({
            "dossier_id": row.get("dossier_id") or row.get("id"),
            "ticker": row.get("ticker"),
            "market": row.get("market"),
            "depth": row.get("depth"),
            "as_of": row.get("as_of"),
            "created_at": row.get("created_at"),
            "elapsed_ms": row.get("elapsed_ms"),
            "coverage": row.get("coverage"),
            "conflict_count": len(row.get("conflict_matrix") or []),
        })
        if len(out) >= cap:
            break
    return {
        "ok": True,
        "items": out,
        "total": len(out),
        "source": "v3_db/dossiers",
        "as_of": _utc_now(),
    }


def get_dossier(home, dossier_id):
    """按 dossier_id 读取单条已落盘的完整 8 维证据包详情。"""
    want = str(dossier_id or "").strip()
    if not want:
        return {"ok": False, "error": {"code": "dossier/bad-id", "message": "id 必填"}}
    try:
        v3_db.init_db(home)
        rows = v3_db.list_events(home, "dossiers", limit=200)
    except Exception as error:  # noqa: BLE001
        return {"ok": False, "error": {"code": "dossier/db-failed", "message": str(error)[:240]}}
    for row in rows:
        if isinstance(row, dict) and (row.get("dossier_id") == want or row.get("id") == want):
            return {"ok": True, "dossier": row, "source": "v3_db/dossiers", "as_of": _utc_now()}
    return {"ok": False, "error": {"code": "dossier/not-found", "message": f"未找到证据包：{want}"}}


def register(app, v3_run, home):
    """注册 ``/api/v3/dossier``、``/api/v3/dossiers`` 与 ``/api/v3/dossiers/detail``。"""

    @app.get("/api/v3/dossier")
    async def v3_dossier(
        ticker: str = "",
        market: str = "",
        depth: str = "full",
        save: bool = True,
    ):
        result = await asyncio.to_thread(
            build_dossier, v3_run, home,
            ticker=ticker, market=market or None, depth=depth, save=save,
        )
        return JSONResponse(status_code=200, content=result)

    @app.get("/api/v3/dossiers")
    async def v3_dossiers(
        ticker: str = "",
        market: str = "",
        limit: int = 20,
    ):
        result = await asyncio.to_thread(
            list_dossiers, home,
            ticker=ticker or None, market=market or None, limit=limit,
        )
        return JSONResponse(status_code=200, content=result)

    @app.get("/api/v3/dossiers/detail")
    async def v3_dossiers_detail(id: str = ""):
        result = await asyncio.to_thread(get_dossier, home, id)
        return JSONResponse(status_code=200, content=result)
