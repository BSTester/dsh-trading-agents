"""V3 本地模拟交易与全机会自动执行 API（``/api/v3/paper/*``）。

全部基于 ``server/paper_trading.py``（SQLite 持久化，默认 100,000 CNY 港/美/A 股共享资金池）
与 ``server/paper_autotrade.py``（默认开启、幂等、风控护栏），零富途下单依赖。
"""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from server import paper_autotrade, paper_trading
from server.paper_trading import PaperOrderError, get_engine

__all__ = ["register"]


def _fail(code: str, message: str, **details: Any) -> JSONResponse:
    return JSONResponse(
        status_code=200,
        content={"ok": False, "error": {"code": code, "message": str(message)[:300], "details": details}},
    )


async def _json_body(request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def register(app, v3_run, home):
    """注册 ``/api/v3/paper/*`` 本地模拟交易与自动执行端点。"""

    @app.get("/api/v3/paper/account")
    async def v3_paper_account(refresh_fx: bool = False):
        def build():
            summary = get_engine(home).account_summary(force_refresh_fx=bool(refresh_fx))
            return {"ok": True, **summary}
        return JSONResponse(status_code=200, content=await asyncio.to_thread(build))

    @app.get("/api/v3/paper/orders")
    async def v3_paper_orders(market: str = "", status: str = "", limit: int = 100):
        def build():
            rows = get_engine(home).list_orders(
                market=market or None,
                status=status or None,
                limit=limit,
            )
            return {
                "ok": True,
                "items": rows,
                "count": len(rows),
                "source": "local/paper_trading.db",
            }
        return JSONResponse(status_code=200, content=await asyncio.to_thread(build))

    @app.get("/api/v3/paper/fills")
    async def v3_paper_fills(market: str = "", limit: int = 100):
        def build():
            rows = get_engine(home).list_fills(market=market or None, limit=limit)
            return {
                "ok": True,
                "items": rows,
                "count": len(rows),
                "source": "local/paper_trading.db",
            }
        return JSONResponse(status_code=200, content=await asyncio.to_thread(build))

    @app.get("/api/v3/paper/ledger")
    async def v3_paper_ledger(limit: int = 100):
        def build():
            rows = get_engine(home).list_cash_ledger(limit=limit)
            return {
                "ok": True,
                "items": rows,
                "count": len(rows),
                "source": "local/paper_trading.db",
            }
        return JSONResponse(status_code=200, content=await asyncio.to_thread(build))

    @app.get("/api/v3/paper/auto-trades")
    async def v3_paper_auto_trades(market: str = "", status: str = "", limit: int = 100):
        def build():
            eng = get_engine(home)
            rows = eng.list_auto_executions(
                market=market or None,
                status=status or None,
                limit=limit,
            )
            return {
                "ok": True,
                "auto_trade_enabled": bool(eng.get_config().get("auto_trade_enabled", True)),
                "items": rows,
                "count": len(rows),
                "source": "local/paper_trading.db",
            }
        return JSONResponse(status_code=200, content=await asyncio.to_thread(build))

    @app.post("/api/v3/paper/order")
    async def v3_paper_order(request: Request):
        body = await _json_body(request)

        def run():
            eng = get_engine(home)
            symbol = str(body.get("symbol") or body.get("ticker") or "").strip()
            side = str(body.get("side") or "").strip().upper()
            raw_qty = body.get("qty")
            order_type = str(body.get("order_type") or "MARKET").strip().upper()
            raw_price = body.get("price")
            raw_mkt_price = body.get("market_price")
            try:
                qty = int(raw_qty) if raw_qty is not None and not isinstance(raw_qty, bool) else 0
            except (TypeError, ValueError):
                return {"ok": False, "error": {"code": "paper/invalid-qty", "message": f"无效数量：{raw_qty!r}", "details": {}}}

            price = float(raw_price) if raw_price not in (None, "") else None
            mkt_price = float(raw_mkt_price) if raw_mkt_price not in (None, "") else None

            # 若市价单未传价格，从真实行情通道自动解析参考价（绝不编造）
            if price is None and mkt_price is None:
                norm_sym = paper_trading.normalize_symbol(symbol)
                summary = eng.account_summary()
                held = next((p for p in summary["positions"] if p["symbol"] == norm_sym), None)
                resolved_px, _src = paper_autotrade.resolve_reference_price(
                    norm_sym, v3_run=v3_run, held_position=held
                )
                mkt_price = resolved_px

            out = eng.place_order(
                symbol=symbol,
                side=side,
                qty=qty,
                price=price,
                order_type=order_type,
                market_price=mkt_price,
                client_order_id=body.get("client_order_id"),
                source_kind=str(body.get("source_kind") or "manual"),
                opportunity_id=body.get("opportunity_id"),
                reason=body.get("reason"),
            )
            return {"ok": True, **out}

        try:
            res = await asyncio.to_thread(run)
        except PaperOrderError as err:
            return _fail(err.code, err.message, **err.details)
        except Exception as err:  # noqa: BLE001
            return _fail("paper/internal", str(err))
        return JSONResponse(status_code=200, content=res)

    @app.post("/api/v3/paper/cancel")
    async def v3_paper_cancel(request: Request):
        body = await _json_body(request)
        order_id = str(body.get("order_id") or "").strip()
        try:
            res = await asyncio.to_thread(get_engine(home).cancel_order, order_id)
        except PaperOrderError as err:
            return _fail(err.code, err.message, **err.details)
        return JSONResponse(status_code=200, content={"ok": True, **res})

    @app.post("/api/v3/paper/config")
    async def v3_paper_config(request: Request):
        body = await _json_body(request)
        try:
            cfg = await asyncio.to_thread(get_engine(home).update_config, body)
        except PaperOrderError as err:
            return _fail(err.code, err.message, **err.details)
        return JSONResponse(status_code=200, content={"ok": True, "config": cfg})

    @app.post("/api/v3/paper/reset")
    async def v3_paper_reset(request: Request):
        body = await _json_body(request)
        cap = body.get("initial_capital")
        auto_en = body.get("auto_trade_enabled")
        clear_log = body.get("clear_auto_log", True)
        try:
            summary = await asyncio.to_thread(
                lambda: get_engine(home).reset_account(
                    initial_capital=float(cap) if cap not in (None, "") else None,
                    auto_trade_enabled=bool(auto_en) if auto_en is not None else None,
                    clear_auto_log=bool(clear_log),
                )
            )
        except PaperOrderError as err:
            return _fail(err.code, err.message, **err.details)
        return JSONResponse(status_code=200, content={"ok": True, **summary})

    @app.post("/api/v3/paper/opportunity")
    async def v3_paper_opportunity(request: Request):
        body = await _json_body(request)
        items = body.get("opportunities") if isinstance(body.get("opportunities"), list) else [body]
        force_enable = bool(body.get("force_enable", False))
        try:
            res = await asyncio.to_thread(
                lambda: paper_autotrade.execute_opportunities(
                    home, items, v3_run=v3_run, force_enable=force_enable
                )
            )
        except PaperOrderError as err:
            return _fail(err.code, err.message, **err.details)
        return JSONResponse(status_code=200, content=res)

    @app.post("/api/v3/paper/scan-opportunities")
    async def v3_paper_scan_opportunities(request: Request):
        body = await _json_body(request)
        markets = body.get("markets") if isinstance(body.get("markets"), list) else None
        tickers = body.get("tickers") if isinstance(body.get("tickers"), list) else None
        res = await asyncio.to_thread(
            lambda: paper_autotrade.scan_and_execute_opportunities(
                home, v3_run=v3_run, markets=markets, tickers=tickers
            )
        )
        return JSONResponse(status_code=200, content=res)
