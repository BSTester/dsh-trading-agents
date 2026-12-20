"""全平台交易机会自动执行管道（默认开启，幂等 + 风控护栏 + 全链路审计）。

统一收口平台所有机会来源，将可交易机会自动转换为本地 SQLite 模拟盘委托并执行：

  1. ``strategy_run`` —— ``POST /api/v3/strategy/run`` 的 PDAT→PET 调仓提案（增持 / 减持）；
  2. ``pi_brain``     —— ``POST /api/v3/brain/pi/analyze`` 的结构化决策（strong_buy / buy / sell / strong_sell）；
  3. ``opportunity_scan`` —— 多市场（港股 HK / 美股 US / A 股 SH/SZ）定时与手动信号扫描
     （基于真实日 K 线动量 + RSI + 均线交叉 + 既有策略提案）；
  4. ``research_proposal`` / ``factor_signal`` / ``manual_opportunity`` —— 通过
     ``POST /api/v3/paper/opportunity`` 传入的任意研究提案或因子信号。

核心纪律：
  * **默认开启**（``paper_account.auto_trade_enabled = True``），可随时在 Web 或 API 一键关闭；
  * **幂等去重**：每条机会按 ``idempotency_key`` 唯一落盘到 ``paper_auto_executions``，
    重复触发直接返回 ``duplicate_skipped``，绝不重复下单；
  * **严格风控护栏**：
      - 尊重 kill switch（``<home>/trading-kill``）与熔断；
      - 市场白名单（``allow_markets``，默认 ``["SH", "HK", "US"]``）；
      - 单笔仓位上限（``max_order_pct``）、单标的总仓位上限（``max_position_pct``）、
        跨市场总敞口上限（``max_total_exposure_pct``）、最低现金留存（``min_cash_reserve_pct``）；
      - 市场最小手数取整（A 股 100 股 + T+1、港股按手数、美股 1 股）+ 含费用现金余额校验；
  * **数据诚实**：取不到真实行情参考价时如实跳过并写明原因，绝不编造价格成交。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from server import paper_trading
from server.paper_trading import (
    PaperOrderError,
    PaperTradingEngine,
    calc_fees,
    currency_of_market,
    get_engine,
    lot_size_for,
    market_chain,
    normalize_symbol,
)

__all__ = [
    "DEFAULT_SCAN_UNIVERSE",
    "compute_idempotency_key",
    "execute_opportunities",
    "process_brain_decision",
    "process_strategy_proposals",
    "resolve_reference_price",
    "scan_and_execute_opportunities",
]

#: 当用户未配置自选池时的多市场默认扫描样本（港/美/A 股代表性高流动性标的）
DEFAULT_SCAN_UNIVERSE = {
    "SH": ["SH.600519", "SH.601318", "SZ.000001"],
    "HK": ["HK.00700", "HK.09988", "HK.03690"],
    "US": ["US.AAPL", "US.MSFT", "US.NVDA"],
}

_BUY_ACTIONS = frozenset({"BUY", "LONG", "ADD", "STRONG_BUY", "增持", "买入", "建仓", "加仓"})
_SELL_ACTIONS = frozenset({"SELL", "REDUCE", "CLOSE", "SHORT", "STRONG_SELL", "减持", "卖出", "清仓"})


def _utc_now_dt() -> datetime:
    return datetime.now(timezone.utc)


def _kill_active(home: str | Path) -> bool:
    return (Path(home).expanduser() / "trading-kill").exists()


def _normalize_action(raw: Any) -> str | None:
    text = str(raw or "").strip()
    upper = text.upper()
    if text in _BUY_ACTIONS or upper in _BUY_ACTIONS:
        return "BUY"
    if text in _SELL_ACTIONS or upper in _SELL_ACTIONS:
        return "SELL"
    return None


def compute_idempotency_key(
    source_kind: str,
    opportunity_id: str,
    symbol: str,
    action: str,
) -> str:
    raw = f"{source_kind}|{opportunity_id}|{symbol}|{action}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def resolve_reference_price(
    symbol: str,
    *,
    explicit_price: float | None = None,
    v3_run: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    price_resolver: Callable[[str], float | None] | None = None,
    held_position: dict[str, Any] | None = None,
) -> tuple[float | None, str]:
    """按优先级解析标的真实参考价，绝不编造价格。"""
    if explicit_price is not None:
        try:
            px = float(explicit_price)
            if math.isfinite(px) and px > 0:
                return px, "opportunity/explicit"
        except (TypeError, ValueError):
            pass

    if price_resolver is not None:
        try:
            px = price_resolver(symbol)
            if px is not None and math.isfinite(float(px)) and float(px) > 0:
                return float(px), "resolver/injected"
        except Exception:  # noqa: BLE001
            pass

    if v3_run is not None:
        # 1) 富途只读实时快照（若已配置富途只读行情通道）
        try:
            snap = v3_run("quote_snapshot", {"code_list": [symbol]})
            if isinstance(snap, dict) and snap.get("ok"):
                val = snap.get("value") or {}
                rows = val.get("rows") or val.get("list") or val.get("snapshots") or (
                    val if isinstance(val, list) else []
                )
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    for key in ("last_price", "cur_price", "price", "close"):
                        cand = row.get(key)
                        if cand is not None and not isinstance(cand, bool):
                            px = float(cand)
                            if math.isfinite(px) and px > 0:
                                return px, "futu/quote_snapshot"
        except Exception:  # noqa: BLE001
            pass

        # 2) 日 K 线最新真实收盘价（富途只读 / Yahoo / AKShare 降级链）
        try:
            env = v3_run("series", {"ticker": symbol, "period": "1d", "limit": 5})
            if isinstance(env, dict) and env.get("ok"):
                val = env.get("value") or {}
                bars = val.get("bars") or val.get("points") or val.get("rows") or []
                for bar in reversed(bars):
                    if not isinstance(bar, dict):
                        continue
                    for key in ("c", "close", "price"):
                        cand = bar.get(key)
                        if cand is not None and not isinstance(cand, bool):
                            px = float(cand)
                            if math.isfinite(px) and px > 0:
                                return px, str(val.get("source") or "series/1d")
        except Exception:  # noqa: BLE001
            pass

    # 3) 卖出时允许回退至该持仓最近一次真实盯市价
    if held_position is not None:
        for key in ("mark_price_local", "cur_price", "avg_cost_local"):
            cand = held_position.get(key)
            if cand is not None:
                px = float(cand)
                if math.isfinite(px) and px > 0:
                    return px, "paper_position/last_mark"

    return None, "missing"


def execute_opportunities(
    home: str | Path,
    opportunities: list[dict[str, Any]],
    *,
    engine: PaperTradingEngine | None = None,
    v3_run: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    price_resolver: Callable[[str], float | None] | None = None,
    force_enable: bool = False,
) -> dict[str, Any]:
    """批量执行交易机会（带幂等、风控护栏与审计落库）。"""
    eng = engine or get_engine(home)
    cfg = eng.get_config()
    enabled = bool(cfg.get("auto_trade_enabled", True))
    results: list[dict[str, Any]] = []
    counts = {"executed": 0, "skipped": 0, "rejected": 0, "duplicate_skipped": 0}

    for idx, opp in enumerate(opportunities or []):
        if not isinstance(opp, dict):
            continue
        source_kind = str(opp.get("source_kind") or "opportunity").strip() or "opportunity"
        raw_sym = opp.get("symbol") or opp.get("ticker") or ""
        try:
            symbol = normalize_symbol(raw_sym)
        except PaperOrderError as err:
            counts["rejected"] += 1
            results.append({
                "symbol": str(raw_sym),
                "source_kind": source_kind,
                "status": "rejected",
                "reason": err.message,
            })
            continue

        mkt = symbol.split(".", 1)[0]
        chain = market_chain(mkt)
        action = _normalize_action(opp.get("action") or opp.get("side") or opp.get("rating"))
        if action is None:
            counts["skipped"] += 1
            results.append({
                "symbol": symbol,
                "market": chain,
                "source_kind": source_kind,
                "status": "skipped",
                "reason": f"非交易方向信号（{opp.get('action') or opp.get('rating')!r}），无需下单",
            })
            continue

        opp_id = str(opp.get("opportunity_id") or f"{source_kind}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M')}-{idx}")
        idem_key = str(opp.get("idempotency_key") or compute_idempotency_key(source_kind, opp_id, symbol, action))

        # 1) 幂等去重
        existing = eng.get_auto_execution_by_key(idem_key)
        if existing is not None:
            counts["duplicate_skipped"] += 1
            results.append({
                "symbol": symbol,
                "market": chain,
                "source_kind": source_kind,
                "opportunity_id": opp_id,
                "idempotency_key": idem_key,
                "action": action,
                "status": "duplicate_skipped",
                "order_id": existing.get("order_id"),
                "reason": f"幂等去重：机会已处理（原状态 {existing.get('status')}）",
            })
            continue

        # 2) 自动交易开关检查
        if not enabled and not force_enable:
            rec = eng.record_auto_execution(
                idempotency_key=idem_key,
                opportunity_id=opp_id,
                source_kind=source_kind,
                symbol=symbol,
                market=chain,
                action=action,
                status="skipped",
                reason="自动交易总开关已关闭（auto_trade_enabled=false）",
                detail={"opportunity": opp},
            )
            counts["skipped"] += 1
            results.append(rec)
            continue

        # 3) Kill switch 检查
        if _kill_active(home):
            rec = eng.record_auto_execution(
                idempotency_key=idem_key,
                opportunity_id=opp_id,
                source_kind=source_kind,
                symbol=symbol,
                market=chain,
                action=action,
                status="skipped",
                reason="kill switch 已生效，暂停自动交易",
                detail={"opportunity": opp},
            )
            counts["skipped"] += 1
            results.append(rec)
            continue

        # 4) 允许市场检查
        allow_markets = [market_chain(m) for m in (cfg.get("allow_markets") or ["SH", "HK", "US"])]
        if chain not in allow_markets:
            rec = eng.record_auto_execution(
                idempotency_key=idem_key,
                opportunity_id=opp_id,
                source_kind=source_kind,
                symbol=symbol,
                market=chain,
                action=action,
                status="skipped",
                reason=f"市场 {chain} 未在自动交易允许清单 {allow_markets} 中",
                detail={"opportunity": opp},
            )
            counts["skipped"] += 1
            results.append(rec)
            continue

        # 5) 冷却期检查（若配置 > 0）
        cooldown_min = int(cfg.get("cooldown_minutes") or 0)
        if cooldown_min > 0:
            last_exec = eng.last_auto_execution_for_symbol(symbol)
            if last_exec and last_exec.get("created_at"):
                try:
                    last_dt = datetime.fromisoformat(str(last_exec["created_at"]).replace("Z", "+00:00"))
                    elapsed = (_utc_now_dt() - last_dt).total_seconds() / 60.0
                    if elapsed < cooldown_min:
                        rec = eng.record_auto_execution(
                            idempotency_key=idem_key,
                            opportunity_id=opp_id,
                            source_kind=source_kind,
                            symbol=symbol,
                            market=chain,
                            action=action,
                            status="skipped",
                            reason=f"{symbol} 处于冷却期内（距上次成交 {elapsed:.1f} 分钟 < {cooldown_min} 分钟）",
                            detail={"opportunity": opp},
                        )
                        counts["skipped"] += 1
                        results.append(rec)
                        continue
                except ValueError:
                    pass

        summary = eng.account_summary()
        held = next((p for p in summary["positions"] if p["symbol"] == symbol), None)
        ref_price, price_source = resolve_reference_price(
            symbol,
            explicit_price=opp.get("price"),
            v3_run=v3_run,
            price_resolver=price_resolver,
            held_position=held,
        )
        if ref_price is None:
            rec = eng.record_auto_execution(
                idempotency_key=idem_key,
                opportunity_id=opp_id,
                source_kind=source_kind,
                symbol=symbol,
                market=chain,
                action=action,
                status="skipped",
                reason=f"无法获取 {symbol} 的真实行情参考价，已跳过（绝不使用估算价）",
                detail={"opportunity": opp, "price_source": price_source},
            )
            counts["skipped"] += 1
            results.append(rec)
            continue

        # 6) 计算目标委托数量（风控仓位约束 + 汇率折算 + 市场手数）
        total_equity = float(summary["total_equity_base"])
        avail_cash = float(summary["available_cash_base"])
        mv_base = float(summary["market_value_base"])
        curr = currency_of_market(mkt)
        fx_rate = float((summary["fx_rates"].get(curr) or {}).get("rate") or 1.0)
        lot = lot_size_for(symbol)
        slip_bps = float(cfg.get("slippage_bps", 5.0))

        qty = 0
        skip_reason = None

        if action == "BUY":
            max_order_pct = float(cfg.get("max_order_pct", 20.0))
            max_pos_pct = float(cfg.get("max_position_pct", 25.0))
            max_exp_pct = float(cfg.get("max_total_exposure_pct", 95.0))
            min_reserve_pct = float(cfg.get("min_cash_reserve_pct", 5.0))
            default_pct = float(cfg.get("default_order_pct", 12.0))

            req_weight = opp.get("target_weight_pct")
            if req_weight is None:
                req_weight = opp.get("targetWeightPct")
            # 若目标权重过小（如策略页 2% 对高价股可能不足 1 手），仍优先按机会指定权重，但受风控上限约束
            target_pct = float(req_weight) if (req_weight is not None and float(req_weight) > 0) else default_pct
            target_pct = min(target_pct, max_order_pct)

            held_mv_base = float(held["mv_base"]) if held else 0.0
            pos_room_base = max(0.0, total_equity * (max_pos_pct / 100.0) - held_mv_base)
            exp_room_base = max(0.0, total_equity * (max_exp_pct / 100.0) - mv_base)
            cash_room_base = max(0.0, avail_cash - total_equity * (min_reserve_pct / 100.0))
            order_cap_base = total_equity * (target_pct / 100.0)

            explicit_qty = opp.get("qty")
            budget_base = min(order_cap_base, pos_room_base, exp_room_base, cash_room_base)
            eff_price_local = ref_price * (1.0 + slip_bps / 10_000.0)

            if explicit_qty is not None and int(explicit_qty) > 0:
                cand_qty = (int(explicit_qty) // lot) * lot
                # 仍需受最大仓位与可用现金预算约束
                max_by_budget = int((budget_base / fx_rate) // (eff_price_local * lot)) * lot if fx_rate > 0 else 0
                qty = min(cand_qty, max_by_budget)
            else:
                if budget_base <= 0 or fx_rate <= 0:
                    qty = 0
                else:
                    raw_lots = int((budget_base / fx_rate) // (eff_price_local * lot))
                    qty = raw_lots * lot

            # 考虑手续费：若总成本超可用资金或预算上限则逐手下调
            while qty > 0:
                fees = calc_fees(mkt, "BUY", qty, eff_price_local)
                need_base = (qty * eff_price_local + fees["total_fee_local"]) * fx_rate
                if need_base <= avail_cash + 1e-6 and need_base <= min(pos_room_base, exp_room_base) + 50.0:
                    break
                qty -= lot

            if qty < lot:
                one_lot_base = (lot * eff_price_local + calc_fees(mkt, "BUY", lot, eff_price_local)["total_fee_local"]) * fx_rate
                if pos_room_base < one_lot_base:
                    skip_reason = f"{symbol} 单标仓位已达上限（上限 {max_pos_pct:.1f}%，已持仓 {held_mv_base:,.2f} CNY）"
                elif exp_room_base < one_lot_base:
                    skip_reason = f"总持仓敞口已达上限（上限 {max_exp_pct:.1f}%，当前市值 {mv_base:,.2f} CNY）"
                else:
                    skip_reason = (
                        f"可分配资金 {budget_base:,.2f} CNY 不足 {symbol} 最小交易单位（{lot} 股需约 {one_lot_base:,.2f} CNY）"
                    )
        else:
            # SELL：按持仓可卖股数执行（支持目标权重减仓或全仓卖出）
            if not held or int(held["qty"]) <= 0:
                skip_reason = f"{symbol} 当前无持仓，无需自动卖出"
            else:
                sellable = int(held["sellable_qty"])
                if sellable <= 0:
                    skip_reason = (
                        f"{symbol} 受 T+1 限制今日可卖为 0（总持仓 {held['qty']} 股，"
                        f"今日买入锁定 {held.get('t1_locked_qty', 0)} 股）"
                    )
                else:
                    explicit_qty = opp.get("qty")
                    if explicit_qty is not None and int(explicit_qty) > 0:
                        req_q = min(int(explicit_qty), sellable)
                        qty = req_q if req_q == sellable else (req_q // lot) * lot
                    else:
                        target_w = opp.get("target_weight_pct")
                        if target_w is None:
                            target_w = opp.get("targetWeightPct")
                        if target_w is not None and float(target_w) > 0 and total_equity > 0:
                            target_mv_base = total_equity * (float(target_w) / 100.0)
                            excess_base = max(0.0, float(held["mv_base"]) - target_mv_base)
                            raw_q = int((excess_base / fx_rate) // ref_price) if (fx_rate > 0 and ref_price > 0) else 0
                            qty = min(sellable, (raw_q // lot) * lot)
                            if qty <= 0:
                                skip_reason = f"{symbol} 当前仓位已低于或接近目标权重 {target_w}%，无需减仓"
                        else:
                            # 减持到 0 或 sell/strong_sell → 卖出全部可卖持仓
                            qty = sellable

        if skip_reason or qty <= 0:
            rec = eng.record_auto_execution(
                idempotency_key=idem_key,
                opportunity_id=opp_id,
                source_kind=source_kind,
                symbol=symbol,
                market=chain,
                action=action,
                status="skipped",
                price_local=ref_price,
                reason=skip_reason or "计算得出委托数量为 0",
                detail={"opportunity": opp, "price_source": price_source},
            )
            counts["skipped"] += 1
            results.append(rec)
            continue

        # 7) 提交至本地 SQLite 模拟盘撮合
        reason_text = str(opp.get("reason") or opp.get("basis") or f"{source_kind} 自动交易机会")[:240]
        try:
            trade_out = eng.place_order(
                symbol=symbol,
                side=action,
                qty=qty,
                price=ref_price,
                order_type=str(opp.get("order_type") or "MARKET").upper(),
                market_price=ref_price,
                client_order_id=f"AUTO-{idem_key[:16]}",
                source_kind=source_kind,
                opportunity_id=opp_id,
                idempotency_key=idem_key,
                reason=reason_text,
            )
            order = trade_out["order"]
            rec = eng.record_auto_execution(
                idempotency_key=idem_key,
                opportunity_id=opp_id,
                source_kind=source_kind,
                symbol=symbol,
                market=chain,
                action=action,
                status="executed",
                order_id=order["order_id"],
                qty=int(order["qty"]),
                price_local=order.get("fill_price") or ref_price,
                notional_base=float(order.get("notional_base") or 0.0),
                reason=reason_text,
                detail={
                    "price_source": price_source,
                    "order_status": order["status"],
                    "fee_base": order.get("fee_base"),
                    "fx_rate": order.get("fx_rate"),
                },
            )
            counts["executed"] += 1
            results.append(rec)
        except PaperOrderError as err:
            rec = eng.record_auto_execution(
                idempotency_key=idem_key,
                opportunity_id=opp_id,
                source_kind=source_kind,
                symbol=symbol,
                market=chain,
                action=action,
                status="rejected",
                qty=qty,
                price_local=ref_price,
                reason=f"{err.code}: {err.message}",
                detail={"error_details": err.details, "price_source": price_source},
            )
            counts["rejected"] += 1
            results.append(rec)

    return {
        "ok": True,
        "auto_trade_enabled": enabled,
        "counts": counts,
        "executions": results,
        "account": eng.account_summary(),
    }


def process_strategy_proposals(
    home: str | Path,
    run_summary: dict[str, Any],
    *,
    v3_run: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    engine: PaperTradingEngine | None = None,
    price_resolver: Callable[[str], float | None] | None = None,
) -> dict[str, Any]:
    """将 ``/api/v3/strategy/run`` 产出的调仓提案自动送入本地模拟盘执行。"""
    proposals = run_summary.get("proposals") if isinstance(run_summary, dict) else []
    as_of = str((run_summary or {}).get("asOf") or datetime.now(timezone.utc).isoformat())
    opps = []
    for idx, p in enumerate(proposals or []):
        if not isinstance(p, dict) or not p.get("ticker"):
            continue
        # 策略提案里的 targetWeightPct 受历史 2% 常量限制时，对高单价标的可能买不到 1 手；
        # 保留提案原值，若为增持则至少按配置 default_order_pct 与提案权重较大值评估（受风控上限兜底）。
        eng = engine or get_engine(home)
        default_pct = float(eng.get_config().get("default_order_pct", 12.0))
        act = _normalize_action(p.get("action"))
        raw_w = p.get("targetWeightPct")
        eff_w = max(float(raw_w or 0.0), default_pct) if act == "BUY" else 0.0
        opps.append({
            "source_kind": "strategy_run",
            "opportunity_id": f"strat-{as_of}-{idx}",
            "symbol": p["ticker"],
            "action": p.get("action"),
            "target_weight_pct": eff_w,
            "price": p.get("price"),
            "reason": p.get("basis") or f"策略研究流水线提案（{p.get('action')}）",
        })
    return execute_opportunities(
        home,
        opps,
        engine=engine,
        v3_run=v3_run,
        price_resolver=price_resolver,
    )


def process_brain_decision(
    home: str | Path,
    dossier: dict[str, Any],
    structured_decision: dict[str, Any] | None,
    *,
    v3_run: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    engine: PaperTradingEngine | None = None,
    price_resolver: Callable[[str], float | None] | None = None,
) -> dict[str, Any] | None:
    """将 Pi 单大脑结构化决策（strong_buy/buy/sell/strong_sell）自动送入本地模拟盘。"""
    if not isinstance(structured_decision, dict):
        return None
    rating = str(structured_decision.get("rating") or "").strip().lower()
    if rating not in ("strong_buy", "buy", "sell", "strong_sell"):
        return {
            "ok": True,
            "skipped": True,
            "reason": f"AI 评级为 {rating or 'unknown'}（观望），不触发交易",
            "executions": [],
        }
    ticker = (dossier or {}).get("ticker") or structured_decision.get("ticker")
    if not ticker:
        return None
    mkt_metrics = (((dossier or {}).get("dimensions") or {}).get("market") or {}).get("data") or {}
    latest_close = (mkt_metrics.get("metrics") or {}).get("latest_close")
    ref_price = structured_decision.get("entry_price") or latest_close
    eng = engine or get_engine(home)
    cfg = eng.get_config()
    base_pct = float(cfg.get("default_order_pct", 12.0))
    weight_pct = min(float(cfg.get("max_order_pct", 20.0)), base_pct * 1.35) if rating == "strong_buy" else base_pct
    opp = {
        "source_kind": "pi_brain",
        "opportunity_id": str((dossier or {}).get("dossier_id") or f"pi-{ticker}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M')}"),
        "symbol": ticker,
        "action": "BUY" if rating in ("strong_buy", "buy") else "SELL",
        "target_weight_pct": weight_pct if rating in ("strong_buy", "buy") else 0.0,
        "price": ref_price,
        "reason": f"Pi 单大脑综合研判 rating={rating}：{str(structured_decision.get('thesis') or '')[:140]}",
    }
    return execute_opportunities(
        home,
        [opp],
        engine=engine,
        v3_run=v3_run,
        price_resolver=price_resolver,
    )


def _compute_rsi(closes: list[float], period: int = 14) -> float | None:
    if len(closes) < period + 1:
        return None
    gains = []
    losses = []
    for i in range(-period, 0):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def _load_scan_universe(home: str | Path, markets: list[str] | None, tickers: list[str] | None) -> list[str]:
    if tickers:
        out = []
        for t in tickers:
            try:
                norm = normalize_symbol(t)
                if norm not in out:
                    out.append(norm)
            except PaperOrderError:
                continue
        return out

    wanted = [market_chain(m) for m in (markets or ["SH", "HK", "US"])]
    out: list[str] = []
    cfg_file = Path(home).expanduser() / "trading-platform.json"
    if cfg_file.is_file():
        try:
            raw = json.loads(cfg_file.read_text(encoding="utf-8"))
            watchlists = raw.get("watchlists") if isinstance(raw, dict) else None
            if isinstance(watchlists, dict):
                for m in wanted:
                    for item in watchlists.get(m) or []:
                        try:
                            norm = normalize_symbol(item)
                            if norm not in out:
                                out.append(norm)
                        except PaperOrderError:
                            continue
            for item in (raw.get("watchlist") or []) if isinstance(raw, dict) else []:
                try:
                    norm = normalize_symbol(item)
                    if market_chain(norm.split(".", 1)[0]) in wanted and norm not in out:
                        out.append(norm)
                except PaperOrderError:
                    continue
        except (OSError, ValueError):
            pass

    if not out:
        for m in wanted:
            for item in DEFAULT_SCAN_UNIVERSE.get(m, []):
                if item not in out:
                    out.append(item)
    return out


def scan_and_execute_opportunities(
    home: str | Path,
    *,
    v3_run: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    markets: list[str] | None = None,
    tickers: list[str] | None = None,
    engine: PaperTradingEngine | None = None,
    price_resolver: Callable[[str], float | None] | None = None,
    bars_provider: Callable[[str], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """扫描港股/美股/A 股真实日线信号（动量 + RSI + 均线），发现机会即自动执行本地模拟交易。"""
    eng = engine or get_engine(home)
    cfg = eng.get_config()
    active_markets = markets or list(cfg.get("allow_markets") or ["SH", "HK", "US"])
    universe = _load_scan_universe(home, active_markets, tickers)
    summary = eng.account_summary()
    held_symbols = {p["symbol"]: p for p in summary["positions"]}

    scanned: list[dict[str, Any]] = []
    discovered: list[dict[str, Any]] = []
    scan_day = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    for sym in universe:
        bars: list[dict[str, Any]] = []
        bar_source = "missing"
        if bars_provider is not None:
            try:
                bars = bars_provider(sym) or []
                bar_source = "provider/injected"
            except Exception:  # noqa: BLE001
                bars = []
        elif v3_run is not None:
            try:
                env = v3_run("series", {"ticker": sym, "period": "1d", "limit": 60})
                if isinstance(env, dict) and env.get("ok"):
                    val = env.get("value") or {}
                    bars = val.get("bars") or val.get("points") or val.get("rows") or []
                    bar_source = str(val.get("source") or "series/1d")
            except Exception:  # noqa: BLE001
                bars = []

        closes = []
        last_date = scan_day
        for b in bars:
            if not isinstance(b, dict):
                continue
            c = b.get("c") if b.get("c") is not None else b.get("close")
            if c is not None and not isinstance(c, bool):
                val = float(c)
                if math.isfinite(val) and val > 0:
                    closes.append(val)
                    if b.get("t") or b.get("date"):
                        last_date = str(b.get("t") or b.get("date"))[:10]

        if len(closes) < 21:
            scanned.append({
                "symbol": sym,
                "market": market_chain(sym.split(".", 1)[0]),
                "status": "no_bars",
                "bars": len(closes),
                "source": bar_source,
            })
            continue

        latest = closes[-1]
        ma5 = sum(closes[-5:]) / 5.0
        ma20 = sum(closes[-20:]) / 20.0
        mom20 = (latest / closes[-21] - 1.0) * 100.0
        rsi14 = _compute_rsi(closes, 14)

        # 用最新行情更新该持仓的盯市价
        if sym in held_symbols:
            eng.update_marks({sym: latest})

        signal = "HOLD"
        reason = f"MA5={ma5:.2f}, MA20={ma20:.2f}, MOM20={mom20:+.2f}%, RSI14={rsi14:.1f}" if rsi14 is not None else ""
        if (ma5 > ma20 and mom20 > 1.0 and (rsi14 is None or rsi14 < 72.0)) or (rsi14 is not None and rsi14 <= 32.0):
            signal = "BUY"
            reason = f"多头/超卖机会触发（{reason}）"
        elif sym in held_symbols and ((ma5 < ma20 and mom20 < -2.0) or (rsi14 is not None and rsi14 >= 78.0)):
            signal = "SELL"
            reason = f"趋势转弱/超买止盈机会触发（{reason}）"

        scanned.append({
            "symbol": sym,
            "market": market_chain(sym.split(".", 1)[0]),
            "status": "ok",
            "latest_close": round(latest, 4),
            "ma5": round(ma5, 4),
            "ma20": round(ma20, 4),
            "mom20_pct": round(mom20, 2),
            "rsi14": round(rsi14, 2) if rsi14 is not None else None,
            "signal": signal,
            "source": bar_source,
            "as_of": last_date,
        })
        if signal in ("BUY", "SELL"):
            discovered.append({
                "source_kind": "opportunity_scan",
                "opportunity_id": f"scan-{last_date}-{sym}-{signal}",
                "symbol": sym,
                "action": signal,
                "price": latest,
                "reason": reason,
            })

    exec_out = execute_opportunities(
        home,
        discovered,
        engine=eng,
        v3_run=v3_run,
        price_resolver=price_resolver,
    )
    return {
        "ok": True,
        "scanned_count": len(scanned),
        "discovered_count": len(discovered),
        "scanned": scanned,
        "auto_trade": exec_out,
        "as_of": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
